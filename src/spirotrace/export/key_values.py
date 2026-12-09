"""The key-values workbook: the dataset cut down to one result per measure.

For a collaborator who needs the results and not the evidence behind them. It
is the wide table with the same column names and the same cells, less the
columns that are evidence (single trials, a second column of one kind, the
predicted value, page numbers) and the recalculated limits and predicted
values. A ``Read me`` sheet says how to read a cell and a ``Dictionary`` sheet
explains every column that is in the file and no other.

The columns are chosen by rule from the column's role, never from a list of
names, so a new layout's measures arrive here without a change.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from spirotrace.model import TRIAL_ROLES, ColumnRole, ObservationKey
from spirotrace.store import Notice, Row, write_bytes

from .dataset import (
    FIXED_COLUMNS,
    WORKBOOK_FILE,
    Dataset,
    add_sheet,
    numeric_columns,
)

KEY_WORKBOOK_FILE = "dataset_key_CONTAINS_DATA.xlsx"
KEY_FIXED_COLUMNS: tuple[str, ...] = tuple(c for c in FIXED_COLUMNS if c != "pages")
KEY_DICTIONARY_COLUMNS: tuple[str, ...] = (
    "name",
    "description",
    "unit",
    "stored_form",
    "kind",
    "source",
    "blank_when",
    "n_records",
    "n_blank",
)


def is_key_observation(key: ObservationKey) -> bool:
    """Whether a printed value is the one result of its measure.

    The result, its limits of normal, percent predicted and z-score are; a
    single trial, a second column of one kind (a second z-score from another
    equation) and the predicted value are evidence and stay in the full dataset.
    """
    return (
        key.column_role not in TRIAL_ROLES
        and key.column_role is not ColumnRole.PREDICTED
        and key.display_position == 1
    )


def is_key_derived(name: str) -> bool:
    """Whether a derived column is a result: of the recalculated reference
    values only the z-scores are (their limits and predicted values are not)."""
    return not name.startswith("gli_") or name.endswith("_z")


def key_columns(dataset: Dataset) -> list[str]:
    """The wide table's columns that go in the key-values sheet, in its order.

    A column with no value in any record is left out: a layout names more
    limits and z-scores than its reports print, and an empty column tells a
    reader nothing.
    """
    names = list(KEY_FIXED_COLUMNS)
    for name in dataset.wide_columns[len(FIXED_COLUMNS) :]:
        key = dataset.column_keys.get(name)
        wanted = is_key_derived(name) if key is None else is_key_observation(key)
        if wanted and any(r.get(name, "") != "" for r in dataset.wide_rows):
            names.append(name)
    return names


READ_ME_TITLE = "Key values of the lung function report dataset"
READ_ME_WARNING = (
    "Contains participant data: record identifiers are participant numbers. "
    "Share it only as the study's approvals allow."
)
READ_ME: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "What this file is",
        (
            (
                "One row per record. A record is one report of one layout in one "
                "file, so a participant with two kinds of report, or a repeat "
                "test, has more than one row."
            ),
            (
                "One result per measure: the value printed on the report with its "
                "limits of normal, percent predicted and z-score, the "
                "post-bronchodilator results, and the values worked out from them."
            ),
            (
                "Left out: single trials, a second column of the same kind (a "
                "second z-score from another reference equation), predicted "
                "values, the recalculated limits and predicted values, and free "
                f"text. They are in the full dataset ({WORKBOOK_FILE})."
            ),
            "A column with no value in any record is also left out.",
        ),
    ),
    (
        "How to read a cell",
        (
            (
                "A value is the number printed on the report, after the checks "
                "and the review described below."
            ),
            (
                "FEV1/FVC, RV/TLC and FRC/TLC are stored as a fraction (0.712), "
                "not a percentage, whatever the report printed. The Dictionary "
                "sheet marks these columns."
            ),
            (
                "A blank cell means there is no usable value: the report did not "
                "print one, it could not be read, or it carries an error that no "
                "reviewer has confirmed or corrected. A blank is never a zero."
            ),
            (
                "n_open_errors and n_open_checks count the values of the whole "
                "record that still carry a flag after review, and n_corrected "
                "the values a reviewer corrected. A value under an open error "
                "that a reviewer confirmed is kept and still counted."
            ),
            (
                "Columns that begin gli_ are z-scores recalculated from the "
                "reference equations, not printed on the report. gli_global_ "
                "uses the race-neutral equation for every participant."
            ),
            (
                "The Dictionary sheet explains every column: what it is, its "
                "unit, when it is blank and how many records have it blank."
            ),
        ),
    ),
    (
        "How the values were checked",
        (
            (
                "Every value read from a report was tested by rules: possible and "
                "typical ranges, agreement between values printed on the same "
                "report, and agreement with the reference equations."
            ),
            (
                "A person looked at each flagged value beside its page and "
                "confirmed it, corrected it or marked it unreadable. Every "
                "answer is kept as a dated record."
            ),
        ),
    ),
)
READ_ME_GENERATED = (
    "Generated by the export and never edited by hand; a correction is made in "
    "review and the file exported again."
)


def read_me_lines(
    n_records: int, n_columns: int, exported_at: str, code_version: str
) -> list[tuple[str, bool]]:
    """The Read me sheet as (text, is a heading). It holds counts, never a value."""
    lines = [(READ_ME_TITLE, True), (READ_ME_WARNING, False)]
    for heading, paragraphs in READ_ME:
        lines += [("", False), (heading, True)]
        lines += [(text, False) for text in paragraphs]
    records = f"{n_records} record" + ("" if n_records == 1 else "s")
    lines += [
        ("", False),
        ("This file", True),
        (f"Exported: {exported_at}", False),
        (f"Code version: {code_version or '(not recorded)'}", False),
        (f"Size: {records}, {n_columns} columns", False),
        (READ_ME_GENERATED, False),
    ]
    return lines


def write_key_workbook(
    path: Path,
    dataset: Dataset,
    dictionary_rows: Sequence[Row],
    *,
    exported_at: str,
    code_version: str,
    notice: Notice | None = None,
) -> Path:
    """``dataset_key_CONTAINS_DATA.xlsx``: Read me, Key values and Dictionary sheets."""
    columns = key_columns(dataset)
    wb = Workbook()
    readme = wb.worksheets[0]
    readme.title = "Read me"
    readme.column_dimensions["A"].width = 110
    lines = read_me_lines(
        len(dataset.wide_rows), len(columns), exported_at, code_version
    )
    for text, heading in lines:
        readme.append([text])
        cell = readme.cell(row=readme.max_row, column=1)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        if heading:
            cell.font = Font(bold=True)
    add_sheet(wb, "Key values", columns, dataset.wide_rows, numeric_columns(dataset))
    kept = set(columns)
    explained = [
        r for r in dictionary_rows if r["section"] == "column" and r["name"] in kept
    ]
    add_sheet(
        wb,
        "Dictionary",
        KEY_DICTIONARY_COLUMNS,
        explained,
        {"n_records", "n_blank"},
        widths={"description": 70, "blank_when": 50},
    )
    buf = io.BytesIO()
    wb.save(buf)
    return write_bytes(path, buf.getvalue(), notice or (lambda _m: None))
