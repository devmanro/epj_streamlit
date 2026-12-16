import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

import fitz  # PyMuPDF
import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from assets.constants.constants import (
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
    COL_TYPE,
    COL_PRODUIT,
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
)


MISSING = "-"

# Output order matches the row dictionary in your supplied script.
OUTPUT_COLUMNS = [
    COL_ESCALE,
    COL_NAVIRE,
    COL_DATE,
    COL_BL,
    COL_ARTICLE,
    COL_DESIGNATION,
    COL_QUANTITE,
    COL_TONAGE,
    COL_CLIENT,
    COL_TYPE,
    COL_CHASSIS_SERIAL,
    COL_MODELE,
    COL_PRODUIT,
    COL_RESTE_TP,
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
]

# Column boundaries as fractions of page width, tuned to the supplied PDF.
# Order: B/L | marks | packages | package type | description |
#        gross weight | measurement | parties | remarks
X_BOUNDS = [
    0.000, 0.134, 0.254, 0.285, 0.336,
    0.534, 0.610, 0.666, 0.932, 1.000,
]

BL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9./-]*$")
PARTY_TAG_PATTERN = re.compile(
    r"(?:<\s*|\b)(SH|CO|NF)\s*:\s*>?",
    re.IGNORECASE,
)
VIN_LABEL_PATTERN = re.compile(
    r"\b(?:VIN(?:\s+NO\.?)?|CHASSIS(?:\s+(?:NO\.?|NUMBER))?)\b",
    re.IGNORECASE,
)
SERIAL_PATTERN = re.compile(r"[A-Z0-9-]{8,25}", re.IGNORECASE)


def group_words_into_lines(words, tolerance=2.8):
    """Group PDF word boxes into visual lines."""
    ordered = sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    groups = []

    for word in ordered:
        center_y = (word[1] + word[3]) / 2

        if not groups or abs(center_y - groups[-1]["center_y"]) > tolerance:
            groups.append({"center_y": center_y, "words": [word]})
        else:
            group = groups[-1]
            group["words"].append(word)
            centers = [(w[1] + w[3]) / 2 for w in group["words"]]
            group["center_y"] = sum(centers) / len(centers)

    return [
        sorted(group["words"], key=lambda w: w[0])
        for group in groups
    ]


def line_text(words_in_line):
    return " ".join(
        str(word[4]).strip()
        for word in words_in_line
        if str(word[4]).strip()
    )


def clean_multiline(lines):
    cleaned = []
    for line in lines:
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line:
            cleaned.append(line)
    return "\n".join(cleaned)


def get_cell_text(words, page_rect, column_index, y_top, y_bottom):
    """Read text from one table column within a row's vertical range."""
    x_left = page_rect.x0 + X_BOUNDS[column_index] * page_rect.width
    x_right = page_rect.x0 + X_BOUNDS[column_index + 1] * page_rect.width

    selected = []
    for word in words:
        center_x = (word[0] + word[2]) / 2
        center_y = (word[1] + word[3]) / 2

        if (
            x_left <= center_x < x_right
            and y_top <= center_y < y_bottom
        ):
            selected.append(word)

    lines = [
        line_text(group)
        for group in group_words_into_lines(selected)
    ]
    return clean_multiline(lines)


def find_bl_entries(words, page_rect):
    """Find B/L numbers in the first table column and their y positions."""
    x_left = page_rect.x0 + X_BOUNDS[0] * page_rect.width
    x_right = page_rect.x0 + X_BOUNDS[1] * page_rect.width

    first_column_words = [
        word for word in words
        if x_left <= (word[0] + word[2]) / 2 < x_right
    ]

    entries = []
    for group in group_words_into_lines(first_column_words):
        candidate = re.sub(r"\s+", "", line_text(group)).upper()
        candidate = candidate.replace("–", "-").replace("—", "-")
        candidate = candidate.strip(".,;:")

        if (
            len(candidate) >= 8
            and any(char.isdigit() for char in candidate)
            and BL_PATTERN.fullmatch(candidate)
        ):
            entries.append({
                "bl_no": candidate,
                "y": min(word[1] for word in group),
            })

    return sorted(entries, key=lambda entry: entry["y"])


def find_subtotal_y(words):
    """Find the subtotal line to exclude it from the final cargo row."""
    for group in group_words_into_lines(words):
        normalized = re.sub(r"[^A-Z]", "", line_text(group).upper())
        if "SUBTOTAL" in normalized:
            return min(word[1] for word in group)
    return None


def parse_local_number(value):
    """Parse numbers that may use a comma as the decimal mark."""
    token = re.sub(r"[^0-9,.\-+]", "", str(value or "").strip())
    if not token:
        return None

    if "," in token and "." in token:
        # The last separator is treated as the decimal separator.
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        if token.count(",") > 1:
            parts = token.split(",")
            token = "".join(parts[:-1]) + "." + parts[-1]
        else:
            token = token.replace(",", ".")
    elif token.count(".") > 1:
        parts = token.split(".")
        token = "".join(parts[:-1]) + "." + parts[-1]

    try:
        number = float(token)
        return int(number) if number.is_integer() else number
    except ValueError:
        return None


def parse_integer_cell(value):
    """Parse package counts and gross weights, including grouped digits."""
    token = re.sub(r"\s+", "", str(value or ""))
    token = re.sub(r"[^0-9,.\-+]", "", token)

    if not token:
        return None

    if re.fullmatch(r"\d+", token):
        return int(token)

    # Examples: 5,285 or 1.944.800
    if re.fullmatch(r"\d{1,3}(?:[,.]\d{3})+", token):
        return int(re.sub(r"[,.]", "", token))

    number = parse_local_number(token)
    if number is not None and float(number).is_integer():
        return int(number)

    return None


def normalize_package_kind(value):
    value = re.sub(r"\s+", " ", value or "").strip()
    # The narrow PDF column sometimes wraps "PACKAGES" as "PACKAGE S".
    return re.sub(r"\bPACKAGE\s+S\b", "PACKAGES", value, flags=re.IGNORECASE)


def extract_ship_and_voyage(first_page_text):
    """Read vessel name and voyage from 'NAME OF SHIP & VOYAGE'."""
    flat_text = re.sub(r"\s+", " ", first_page_text or "").strip()

    match = re.search(
        r"NAME\s+OF\s+SHIP\s*(?:&|AND)\s*VOYAGE\s*:?\s*"
        r"(.+?)(?=\s+PORT\s+OF\b|$)",
        flat_text,
        flags=re.IGNORECASE,
    )

    if not match:
        return "", ""

    value = match.group(1).strip(" :")
    voyage_match = re.fullmatch(r"(.+?)\s*/\s*([A-Z0-9-]+)", value, re.IGNORECASE)

    if voyage_match and any(char.isdigit() for char in voyage_match.group(2)):
        return voyage_match.group(1).strip(), voyage_match.group(2).strip()

    return value, ""


def extract_imo(all_text):
    """Find a seven-digit IMO number anywhere in the manifest."""
    match = re.search(
        r"\bIMO(?:\s+(?:NO\.?|NUMBER))?\s*[:#]?\s*(\d{7})\b",
        all_text or "",
        flags=re.IGNORECASE,
    )
    return match.group(1) if match else ""


def format_manifest_date(value):
    """Format a supplied date like the existing script: DD/MM/YYYY."""
    if not value or value.strip() == MISSING:
        return MISSING

    value = value.strip()
    for date_format in (
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y",
        "%d-%m-%Y",
    ):
        try:
            return datetime.strptime(value, date_format).strftime("%d/%m/%Y")
        except ValueError:
            pass

    return value


def split_parties(raw):
    """Split the party block into shipper, consignee, and notify fields."""
    parties = {"SH": "", "CO": "", "NF": ""}
    matches = list(PARTY_TAG_PATTERN.finditer(raw or ""))

    for index, match in enumerate(matches):
        code = match.group(1).upper()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(raw)
        content = raw[match.end():end].strip(" \t\r\n<> ")

        if content:
            parties[code] = (
                parties[code] + "\n" + content
                if parties[code]
                else content
            )

    return parties


def select_client(parties):
    """Prefer the notify party; fall back to consignee when appropriate."""
    notify = parties.get("NF", "").strip()
    consignee = parties.get("CO", "").strip()

    if notify and not re.search(r"SAME\s+AS\s+CONSIGNEE", notify, re.IGNORECASE):
        return notify

    return consignee or notify or MISSING


def extract_vins(description):
    """Extract VIN/chassis values, including multiple VINs under one label."""
    lines = (description or "").splitlines()
    found = []

    def add(value):
        value = value.strip().upper()
        if value and any(char.isdigit() for char in value) and value not in found:
            found.append(value)

    for index, line in enumerate(lines):
        label_match = VIN_LABEL_PATTERN.search(line)
        if not label_match:
            continue

        # VIN may appear on the same line as the label.
        tail = line[label_match.end():]
        for candidate in SERIAL_PATTERN.findall(tail.upper()):
            add(candidate)

        # Or it may be on one or more following lines, as with the two trailers.
        next_index = index + 1
        while next_index < len(lines):
            candidate = lines[next_index].strip().upper()
            if SERIAL_PATTERN.fullmatch(candidate) and any(
                char.isdigit() for char in candidate
            ):
                add(candidate)
                next_index += 1
            else:
                break

    return found


def extract_models(description):
    """Extract explicitly labelled models and bus models such as TS9/TS10."""
    models = []

    def add(value):
        value = re.sub(r"\s+", " ", value or "").strip(" :.")
        if value and value not in models:
            models.append(value)

    for line in (description or "").splitlines():
        match = re.search(r"\bMODEL\b\s*[:：]?\s*(.+)", line, re.IGNORECASE)
        if match:
            add(match.group(1))

    # The bus models in this manifest appear in phrases such as "NEW BUS TS9".
    for model in re.findall(
        r"\bTS\s*\d+[A-Z0-9-]*\b",
        (description or "").upper(),
    ):
        add(re.sub(r"\s+", "", model))

    return models


def build_observation(party_raw, remarks, measurement_raw, voyage, gross_raw=None):
    """Keep manifest details that do not have dedicated output columns."""
    parts = []

    if voyage:
        parts.append(f"Voyage: {voyage}")

    if measurement_raw:
        parts.append(f"Measurement (CBM): {measurement_raw}")

    if party_raw:
        parts.append(f"Original shipper/consignee/notify block:\n{party_raw}")

    if remarks:
        parts.append(f"Remarks:\n{remarks}")

    if gross_raw:
        parts.append(f"Gross weight as printed: {gross_raw}")

    return "\n\n".join(parts)


def save_excel(rows, output_path):
    """Write only the imported COL_* headers to the Excel manifest sheet."""
    df = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Manifest")
        ws = writer.sheets["Manifest"]

        header_fill = PatternFill("solid", fgColor="1F4E78")
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = Font(bold=True, color="FFFFFF")
            cell.alignment = Alignment(vertical="center", wrap_text=True)

        wide_columns = {
            COL_DESIGNATION: 55,
            COL_CLIENT: 42,
            COL_CHASSIS_SERIAL: 26,
            COL_MODELE: 26,
            COL_OBSERVATION: 55,
            COL_ARTICLE: 30,
        }

        for column_index, header in enumerate(OUTPUT_COLUMNS, start=1):
            ws.column_dimensions[get_column_letter(column_index)].width = (
                wide_columns.get(header, 20)
            )

        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)

        for column_index, header in enumerate(OUTPUT_COLUMNS, start=1):
            if header == COL_QUANTITE:
                number_format = "#,##0"
            elif header in (COL_TONAGE, COL_SURFACE):
                number_format = "#,##0.###"
            else:
                continue

            for row_index in range(2, ws.max_row + 1):
                ws.cell(row=row_index, column=column_index).number_format = number_format

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        ws.sheet_view.showGridLines = False


def main():
    parser = argparse.ArgumentParser(
        description="Extract a ship manifest PDF into the application's Excel columns."
    )
    parser.add_argument("pdf", type=Path, help="Input searchable manifest PDF")
    parser.add_argument("-o", "--output", type=Path, help="Output .xlsx path")
    parser.add_argument(
        "--escale",
        default=MISSING,
        help="Escale number (not present in the sample PDF)",
    )
    parser.add_argument(
        "--date",
        dest="manifest_date",
        default=MISSING,
        help="Manifest date, e.g. 2026-05-20 (not present in the sample PDF)",
    )
    parser.add_argument(
        "--imo",
        default="",
        help="IMO number; overrides any IMO found in the PDF",
    )
    parser.add_argument(
        "--cargo-type",
        default="diver",
        help="Value for COL_CARGO_TYPE; default: diver",
    )
    args = parser.parse_args()

    if not args.pdf.is_file():
        parser.error(f"PDF file not found: {args.pdf}")

    output_path = args.output or args.pdf.with_name(
        args.pdf.stem + "_manifest.xlsx"
    )

    try:
        with fitz.open(str(args.pdf)) as pdf:
            if pdf.page_count == 0:
                raise RuntimeError("The PDF contains no pages.")

            page_texts = [page.get_text("text") for page in pdf]
            all_text = "\n".join(page_texts)
            ship_name, voyage = extract_ship_and_voyage(page_texts[0])

            imo_number = args.imo.strip() or extract_imo(all_text) or MISSING
            manifest_date = format_manifest_date(args.manifest_date)
            escale = args.escale.strip() or MISSING
            cargo_type = args.cargo_type.strip() or MISSING

            rows = []
            total_words = 0

            for page_number, page in enumerate(pdf, start=1):
                words = page.get_text("words")
                total_words += len(words)

                if not words:
                    continue

                entries = find_bl_entries(words, page.rect)
                subtotal_y = find_subtotal_y(words)

                for index, entry in enumerate(entries):
                    y_top = max(page.rect.y0, entry["y"] - 2.0)

                    if index + 1 < len(entries):
                        y_bottom = entries[index + 1]["y"] - 2.0
                    elif subtotal_y is not None:
                        y_bottom = subtotal_y - 1.0
                    else:
                        y_bottom = page.rect.y1

                    y_bottom = min(y_bottom, page.rect.y1)
                    if y_bottom <= y_top:
                        continue

                    def cell(column_index):
                        return get_cell_text(
                            words, page.rect, column_index, y_top, y_bottom
                        )

                    marks = cell(1)
                    quantity_raw = cell(2)
                    package_kind = normalize_package_kind(cell(3))
                    description = cell(4)
                    gross_raw = cell(5)
                    measurement_raw = cell(6)
                    party_raw = cell(7)
                    remarks = cell(8)

                    quantity = parse_integer_cell(quantity_raw)
                    gross_kg = parse_integer_cell(gross_raw)
                    measurement = parse_local_number(measurement_raw)

                    tonnage = (
                        round(gross_kg / 1000, 3)
                        if gross_kg is not None
                        else MISSING
                    )

                    parties = split_parties(party_raw)
                    vins = extract_vins(description)
                    models = extract_models(description)

                    observation = build_observation(
                        party_raw=party_raw,
                        remarks=remarks,
                        measurement_raw=measurement_raw,
                        voyage=voyage,
                        gross_raw=gross_raw if gross_kg is None else None,
                    )

                    rows.append({
                        COL_ESCALE: escale,
                        COL_NAVIRE: ship_name or MISSING,
                        COL_DATE: manifest_date,
                        COL_BL: entry["bl_no"],
                        COL_ARTICLE: marks or MISSING,
                        COL_DESIGNATION: description or MISSING,
                        COL_QUANTITE: (
                            quantity if quantity is not None
                            else quantity_raw or MISSING
                        ),
                        COL_TONAGE: tonnage,
                        COL_CLIENT: select_client(parties),
                        COL_TYPE: package_kind or MISSING,
                        COL_CHASSIS_SERIAL: "\n".join(vins) if vins else MISSING,
                        COL_MODELE: "\n".join(models) if models else MISSING,
                        COL_PRODUIT: "",
                        COL_RESTE_TP: MISSING,
                        COL_SITUATION: MISSING,
                        COL_OBSERVATION: observation or MISSING,
                        COL_POSITION: MISSING,
                        COL_TRANSIT: MISSING,
                        COL_CLES: MISSING,
                        # This manifest column is CBM, not a literal surface area.
                        COL_SURFACE: (
                            measurement if measurement is not None
                            else measurement_raw or MISSING
                        ),
                        COL_DRB_TYPE: MISSING,
                        COL_DATE_ENLEV: MISSING,
                        COL_CARGO_TYPE: cargo_type,
                        COL_IMO_NAVIRE: imo_number,
                    })

        if total_words == 0:
            raise RuntimeError(
                "No selectable text was found. If this PDF is scanned, "
                "OCR it first and run the script on the searchable copy."
            )

        if not rows:
            raise RuntimeError(
                "No B/L rows were detected. The PDF's column positions may "
                "differ; adjust X_BOUNDS near the top of the script."
            )

        save_excel(rows, output_path)

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Extracted {len(rows)} B/L rows.")
    print(f"Saved Excel file: {output_path}")
    return 0


def extract_pdf_manifest_to_excel(
    pdf_source,
    output_path,
    escale=MISSING,
    manifest_date=MISSING,
    imo="",
    cargo_type="diver",
):
    """
    Converts a searchable manifest PDF (file path or UploadedFile stream)
    into the application's standard Excel format.
    """
    imo_number = (imo or "").strip() or MISSING
    manifest_date_fmt = format_manifest_date(manifest_date)
    escale_val = (escale or "").strip() or MISSING
    cargo_type_val = (cargo_type or "").strip() or MISSING

    # Support both file paths and Streamlit UploadedFile objects
    if hasattr(pdf_source, "read"):
        pdf_source.seek(0)
        doc = fitz.open(stream=pdf_source.read(), filetype="pdf")
    else:
        doc = fitz.open(str(pdf_source))

    with doc as pdf:
        if pdf.page_count == 0:
            raise RuntimeError("The PDF contains no pages.")

        page_texts = [page.get_text("text") for page in pdf]
        all_text = "\n".join(page_texts)
        ship_name, voyage = extract_ship_and_voyage(page_texts[0])

        if imo_number == MISSING:
            imo_number = extract_imo(all_text) or MISSING

        rows = []
        total_words = 0

        for page in pdf:
            words = page.get_text("words")
            total_words += len(words)
            if not words:
                continue

            entries = find_bl_entries(words, page.rect)
            subtotal_y = find_subtotal_y(words)

            for index, entry in enumerate(entries):
                y_top = max(page.rect.y0, entry["y"] - 2.0)
                if index + 1 < len(entries):
                    y_bottom = entries[index + 1]["y"] - 2.0
                elif subtotal_y is not None:
                    y_bottom = subtotal_y - 1.0
                else:
                    y_bottom = page.rect.y1

                y_bottom = min(y_bottom, page.rect.y1)
                if y_bottom <= y_top:
                    continue

                def cell(column_index):
                    return get_cell_text(
                        words, page.rect, column_index, y_top, y_bottom
                    )

                marks = cell(1)
                quantity_raw = cell(2)
                package_kind = normalize_package_kind(cell(3))
                description = cell(4)
                gross_raw = cell(5)
                measurement_raw = cell(6)
                party_raw = cell(7)
                remarks = cell(8)

                quantity = parse_integer_cell(quantity_raw)
                gross_kg = parse_integer_cell(gross_raw)
                measurement = parse_local_number(measurement_raw)

                tonnage = (
                    round(gross_kg / 1000, 3)
                    if gross_kg is not None
                    else MISSING
                )

                parties = split_parties(party_raw)
                vins = extract_vins(description)
                models = extract_models(description)

                observation = build_observation(
                    party_raw=party_raw,
                    remarks=remarks,
                    measurement_raw=measurement_raw,
                    voyage=voyage,
                    gross_raw=gross_raw if gross_kg is None else None,
                )

                rows.append({
                    COL_ESCALE: escale_val,
                    COL_NAVIRE: ship_name or MISSING,
                    COL_DATE: manifest_date_fmt,
                    COL_BL: entry["bl_no"],
                    COL_ARTICLE: marks or MISSING,
                    COL_DESIGNATION: description or MISSING,
                    COL_QUANTITE: (
                        quantity if quantity is not None
                        else quantity_raw or MISSING
                    ),
                    COL_TONAGE: tonnage,
                    COL_CLIENT: select_client(parties),
                    COL_TYPE: package_kind or MISSING,
                    COL_CHASSIS_SERIAL: "\n".join(vins) if vins else MISSING,
                    COL_MODELE: "\n".join(models) if models else MISSING,
                    COL_PRODUIT: "",
                    COL_RESTE_TP: MISSING,
                    COL_SITUATION: MISSING,
                    COL_OBSERVATION: observation or MISSING,
                    COL_POSITION: MISSING,
                    COL_TRANSIT: MISSING,
                    COL_CLES: MISSING,
                    COL_SURFACE: (
                        measurement if measurement is not None
                        else measurement_raw or MISSING
                    ),
                    COL_DRB_TYPE: MISSING,
                    COL_DATE_ENLEV: MISSING,
                    COL_CARGO_TYPE: cargo_type_val,
                    COL_IMO_NAVIRE: imo_number,
                })

    if total_words == 0:
        raise RuntimeError(
            "No selectable text was found. OCR scanned PDFs before uploading."
        )
    if not rows:
        raise RuntimeError(
            "No B/L rows were detected. Adjust X_BOUNDS if the layout differs."
        )

    save_excel(rows, Path(output_path))
    return str(output_path)

