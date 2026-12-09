"""The page view: every value read from one page, where it sits on the page and
how it got into the dataset.

The review queue shows one flagged value at a time. This shows a whole page at
once, so a reviewer can see what was captured, what was not, and what each
captured value became. It only reads: nothing here writes an event or a file.

"What it became" is worked out by the dataset's own rules (``blank_reason`` and
``format_value`` of the export), so the view cannot say a value is in the
dataset when the export would leave it blank.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from spirotrace.checks import Flag, Severity
from spirotrace.export.dataset import (
    OUT_OF_DATASET,
    TREND_ROLES,
    blank_reason,
    format_value,
)
from spirotrace.ingest.second_ocr import crop_box
from spirotrace.model import TRIAL_ROLES, ObservationKey, Page
from spirotrace.resolve import MergedEvents, ResolvedValue
from spirotrace.store import ReadRecord

from .queue import shown_value

OUTCOMES: tuple[tuple[str, str], ...] = (
    ("read", "read, no flag"),
    ("check", "read, open check"),
    ("confirmed", "confirmed in review"),
    ("corrected", "corrected in review"),
    ("kept", "kept on reviewer's answer: open error"),
    ("error", "blank: open error"),
    ("unusable", "blank: unreadable, excluded or disagreed"),
    ("none", "nothing printed"),
)
"""How a value stands, in the order the legend lists them: (code, wording)."""
_LABEL = dict(OUTCOMES)
_GRID = 100_000
"""Boxes are sent as fractions of the page; worked out on a grid this fine."""


def outcome_of(rv: ResolvedValue) -> str:
    """The outcome code of a resolved value whose ``open_severity`` is current."""
    reason = blank_reason(rv)
    if reason == "open error":
        return "error"
    if reason in ("unreadable", "excluded", "reviewer_disagreement"):
        return "unusable"
    if reason:  # empty, dash or not on the page
        return "none"
    if rv.kept_on_confirmation:
        return "kept"
    if rv.status in ("corrected", "confirmed"):
        return rv.status
    return "check" if rv.open_severity == "check" else "read"


def value_name(key: ObservationKey) -> str:
    """The value's name as the review queue writes it above an item."""
    name = f"{key.parameter.value} · {key.column_role.value}"
    if key.column_role in TRIAL_ROLES:
        return f"{name} {key.display_position}" + (
            " (best)" if key.display_position == 1 else ""
        )
    return name + (f" {key.display_position}" if key.display_position > 1 else "")


def stack_layers(boxes: Sequence[Sequence[float]]) -> list[int]:
    """The layer of each box on the screen: 1 at the bottom, the smallest on top.

    A free-text block can cover a whole table. Drawn in reading order it would
    lie over the cells inside it and take every hover and click meant for them,
    so boxes are stacked by area; boxes of one size keep their order.
    """
    by_size = sorted(
        range(len(boxes)),
        key=lambda i: (
            -(boxes[i][2] - boxes[i][0]) * (boxes[i][3] - boxes[i][1]),
            i,
        ),
    )
    layers = [0] * len(boxes)
    for layer, i in enumerate(by_size, start=1):
        layers[i] = layer
    return layers


def _where_kept(key: ObservationKey) -> str:
    if key.parameter in OUT_OF_DATASET:
        return "kept in the free-text file, not the dataset table"
    if key.column_role in TREND_ROLES:
        return "kept in the long file, not the dataset table"
    return ""


def build_page_view(
    rec: ReadRecord,
    page_no: int,
    pages: Sequence[int],
    page: Page | None,
    values: Mapping[ObservationKey, ResolvedValue],
    open_flags: Sequence[Flag],
    merged: MergedEvents,
    reviewer: str,
) -> dict[str, Any]:
    """What the screen shows for one page of one record.

    ``open_flags`` are the record's flags as the review session holds them
    (rerun after each answer); they, not the resolve run's own, say whether a
    value is still under an error.
    """
    by_key: dict[ObservationKey, list[Flag]] = {}
    for f in open_flags:
        for k in f.keys:
            by_key.setdefault(k, []).append(f)
    placed: list[dict[str, Any]] = []
    unplaced: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for key, obs in rec.observations.items():
        rv = values.get(key)
        if key.page != page_no or rv is None:
            continue
        flags = by_key.get(key, [])
        severity = (
            "error"
            if any(f.severity is Severity.ERROR for f in flags)
            else "check"
            if any(f.severity is Severity.CHECK for f in flags)
            else ""
        )
        rv = replace(rv, open_severity=severity)
        outcome = outcome_of(rv)
        blank = blank_reason(rv)
        answers = merged.latest.get(key.to_string(), {})
        mine = answers.get(reviewer)
        box = None
        if obs.bbox is not None and page is not None:
            x0, y0, x1, y1 = crop_box(
                obs, page, (_GRID, _GRID), margin_x=0, margin_y=0
            )
            if x1 > x0 and y1 > y0:
                box = [x0 / _GRID, y0 / _GRID, x1 / _GRID, y1 / _GRID]
        label = _LABEL[outcome]
        entry: dict[str, Any] = {
            "key": key.to_string(),
            "name": value_name(key),
            "box": box,
            "raw": obs.raw_text,
            "value": shown_value(rv.resolved),
            "state": rv.resolved.value_state.value,
            "unit": obs.unit or "",
            "dataset": "" if blank else format_value(rv),
            "blank_because": blank.replace("_", " "),
            "kept_elsewhere": _where_kept(key),
            "outcome": outcome,
            "label": label,
            "flags": [
                {
                    "rule_id": f.rule_id,
                    "severity": f.severity.value,
                    "message": f.message,
                }
                for f in flags
            ],
            "answer": ""
            if mine is None
            else f"{mine.action} {mine.value}".strip(),
            "other_answers": sum(1 for r in answers if r != reviewer),
            "struck": rv.resolved.struck,
            "marked": obs.marked,
            "read_method": obs.read_method.value,
        }
        counts[label] += 1
        (unplaced if box is None else placed).append(entry)
    placed.sort(key=lambda e: (round(e["box"][1], 3), e["box"][0]))
    for entry, layer in zip(
        placed, stack_layers([e["box"] for e in placed]), strict=True
    ):
        entry["layer"] = layer
    unplaced.sort(key=lambda e: e["name"])
    return {
        "record_id": rec.record_id,
        "layout": rec.record.layout,
        "page": page_no,
        "pages": list(pages),
        "boxes": placed,
        "unplaced": unplaced,
        "counts": dict(counts),
        "legend": [
            {"outcome": code, "label": label, "n": counts[label]}
            for code, label in OUTCOMES
            if counts[label]
        ],
        "notes": [
            f"{f.rule_id}: {f.message}"
            for f in open_flags
            if f.record_level and f.severity is not Severity.NOTE
        ],
    }
