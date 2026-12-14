"""A small synthetic project for the worklist tests: two records with an error
on two values, a stated pattern that disagrees with the numbers, an abnormal
result, a record problem that names no value and a place for a value the
reader did not find. Synthetic only."""

from __future__ import annotations

from pathlib import Path

import pytest
import test_pipeline
from checks_helpers import P, R
from test_pipeline import fake_reader, project

from spirotrace.config import load_settings
from spirotrace.layouts import build_observation
from spirotrace.layouts import conditions as cond
from spirotrace.model import ObservationKey
from spirotrace.pipeline import run_project
from spirotrace.store import RawStore, read_raw

SPEC = {
    (P.FEV1, R.PRE): "1.80",
    (P.FVC, R.PRE): "3.60",
    (P.FEV1_FVC, R.PRE): "0.500",
    (P.FEV1_FVC, R.LLN): "0.680",
    (P.FEV1, R.Z): "-3.00",
    (P.FEV1_FVC, R.Z): "-2.50",
    (P.FVC, R.Z): "-0.20",
    # FEV1 above FVC after the bronchodilator: an error on two values
    (P.FEV1, R.POST): "4.00",
    (P.FVC, R.POST): "3.00",
    # the report states normal; the numbers give obstruction
    (P.INTERPRETATION_PATTERN, R.FREE_TEXT): "normal",
}


def reader(path: Path, settings, used_ids: set[str], cache_dir=None):
    read = fake_reader(path, settings, used_ids, cache_dir)
    rec = read.records[0]
    if path.stem == "12":
        # a problem that names no value, and a place for a value not found
        rec.note(cond.FIELD_NOT_LOCATED, "height", 1)
        key = ObservationKey(
            read.file_hash, 1, "layout_x", P.INTERPRETATION_SPIROMETRY, R.MEASURED, 1
        )
        rec.observations[key] = build_observation(
            key, rec.record_id, 1, "", None, not_on_page=True
        ).observation
    return read


def worklist_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, RawStore]:
    monkeypatch.setattr(test_pipeline, "SPEC", SPEC)
    folder = project(tmp_path)
    run_project(folder, load_settings(folder), reader)
    return folder, read_raw(folder / "outputs" / "raw")
