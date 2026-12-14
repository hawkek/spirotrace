"""pipeline and cli: init, run with a fake reader, the raw store and stamp, export.

The fake reader builds records from cell texts without a layout; a tiny
text-layer PDF stands in for a report. Everything is synthetic, in tmp_path.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from checks_helpers import P, R, cells
from pdf_helpers import make_pdf

from spirotrace import cli, pipeline
from spirotrace.config import load_settings
from spirotrace.ingest import file_hash_of
from spirotrace.model import Page, Record, TextSource
from spirotrace.pipeline import (
    PipelineError,
    export_project,
    load_reader,
    pdf_files,
    run_project,
)
from spirotrace.store import Event, append_event, read_raw
from spirotrace.store.outputs import DERIVED_FILE, RESOLVED_FILE

SPEC = {
    (P.FEV1, R.PRE): "3.05",
    (P.FVC, R.PRE): "3.70",
    (P.FEV1_FVC, R.PRE): "0.824",
    (P.FEV1, R.Z): "-0.50",
    (P.FEV1_FVC, R.Z): "-0.10",
    (P.FVC, R.Z): "x",
}


class FileRead:
    def __init__(self, file_hash: str, pages, records):
        self.file_hash, self.pages, self.records = file_hash, pages, records


def fake_reader(path: Path, settings, used_ids: set[str], cache_dir=None) -> FileRead:
    """Reads the cell spec for the file name; raises on a 'bad' file."""
    if path.stem.startswith("bad"):
        raise ValueError("corrupt")
    data = path.read_bytes()
    h = file_hash_of(data)
    rec = cells(SPEC, path.stem)
    record = Record(path.stem, h, "layout_x", path.stem, (1,))
    rec.record = record
    # re-key the observations on this file's hash
    obs = {}
    for k, o in rec.observations.items():
        nk = type(k)(
            h, k.page, k.template_id, k.parameter, k.column_role, k.display_position
        )
        obs[nk] = type(o)(**{**{f: getattr(o, f) for f in o.__slots__}, "key": nk})
    rec.observations = obs
    rec.conditions = [
        type(c)(
            c.record_id,
            c.page,
            None
            if c.key is None
            else type(c.key)(
                h,
                c.key.page,
                c.key.template_id,
                c.key.parameter,
                c.key.column_role,
                c.key.display_position,
            ),
            c.code,
            c.detail,
        )
        for c in rec.conditions
    ]
    used_ids.add(path.stem)
    page = Page(h, 1, "summary", 1, 10, 0, 0.0, 0.2, TextSource.TEXT_LAYER)
    return FileRead(h, [page], [rec])


def project(tmp_path: Path, reader: str = "") -> Path:
    assert cli.main(["init", str(tmp_path)]) == 0
    (tmp_path / "spiro.toml").write_text(
        f'[templates]\nreader = "{reader}"\n' if reader else "", encoding="utf-8"
    )
    for name in ("11", "12"):
        (tmp_path / "reports" / f"{name}.pdf").write_bytes(
            make_pdf([[(name, 50, 800)]])
        )
    return tmp_path


# --- init ------------------------------------------------------------------------


def test_init_creates_folders_and_never_overwrites(tmp_path: Path, capsys) -> None:
    folder = tmp_path / "study"
    assert cli.main(["init", str(folder)]) == 0
    for name in ("reports", "cache", "review", "outputs", "share"):
        assert (folder / name).is_dir()
    text = (folder / "spiro.toml").read_text(encoding="utf-8")
    assert "[templates]" in text and "reader" in text
    load_settings(folder)  # the generated file is valid and all defaults
    (folder / "spiro.toml").write_text("[ocr]\nsecond_ocr = true\n", encoding="utf-8")
    (folder / "stray.pdf").write_bytes(make_pdf([[("x", 50, 800)]]))
    assert cli.main(["init", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "kept as it is" in out and "1 PDF(s) in the project folder" in out
    assert (folder / "spiro.toml").read_text(encoding="utf-8").startswith("[ocr]")


# --- the reader ----------------------------------------------------------------------


def test_missing_reader_names_the_key(tmp_path: Path) -> None:
    s = load_settings(project(tmp_path))
    with pytest.raises(PipelineError, match="templates\\] reader"):
        load_reader(s, tmp_path)


def test_reader_import_errors_are_pipeline_errors(tmp_path: Path) -> None:
    with pytest.raises(PipelineError, match="no_such_module"):
        load_reader(load_settings(project(tmp_path, "no_such_module.x:fn")), tmp_path)
    with pytest.raises(PipelineError, match="module:function"):
        load_reader(load_settings(project(tmp_path, "json")), tmp_path)
    with pytest.raises(PipelineError, match="no function"):
        load_reader(load_settings(project(tmp_path, "json:nope")), tmp_path)


def test_reader_from_templates_dirs(tmp_path: Path) -> None:
    folder = project(tmp_path)
    (folder / "mods").mkdir()
    (folder / "mods" / "my_reader.py").write_text(
        "def read(*a, **k):\n    return None\n", encoding="utf-8"
    )
    (folder / "spiro.toml").write_text(
        '[templates]\nreader = "my_reader:read"\ndirs = ["mods"]\n', encoding="utf-8"
    )
    fn = load_reader(load_settings(folder), folder)
    assert fn.__name__ == "read"


def test_second_ocr_without_tesseract_stops_before_ingest(
    tmp_path: Path, monkeypatch
) -> None:
    folder = project(tmp_path)
    (folder / "spiro.toml").write_text("[ocr]\nsecond_ocr = true\n", encoding="utf-8")
    monkeypatch.setattr(pipeline, "tesseract_tool", lambda configured: None)
    with pytest.raises(PipelineError, match="Tesseract was not found"):
        run_project(folder, load_settings(folder), fake_reader)
    assert not (folder / "outputs" / "raw").exists()


class _FakeTool:
    version = "fake-1"

    def page_words(self, image):
        return []

    def cell(self, image):
        return "3.05", 95.0


def test_second_ocr_run_fills_second_readings_and_the_cache(
    tmp_path: Path, monkeypatch
) -> None:
    folder = project(tmp_path)
    (folder / "spiro.toml").write_text("[ocr]\nsecond_ocr = true\n", encoding="utf-8")
    monkeypatch.setattr(pipeline, "tesseract_tool", lambda configured: _FakeTool())
    result = run_project(folder, load_settings(folder), fake_reader)
    assert result.second_ocr is not None and result.second_ocr.cells > 0
    back = read_raw(folder / "outputs" / "raw")
    fev1 = [
        o
        for r in back.records
        for k, o in r.observations.items()
        if k.parameter is P.FEV1 and k.column_role is R.PRE
    ]
    assert fev1 and all(o.second_reading == "3.05" for o in fev1)
    assert any(f.rule_id == "ocr.second_reading_agrees" for f in back.flags)
    assert back.stamp["tesseract_version"] == "fake-1" and back.stamp["second_ocr"]
    assert list((folder / "cache" / "second_ocr").glob("*.csv"))
    text = "\n".join(result.summary_lines())
    assert "second OCR: cells" in text


# --- run -------------------------------------------------------------------------------


def test_run_writes_the_raw_store_and_counts_only(tmp_path: Path) -> None:
    folder = project(tmp_path)
    (folder / "reports" / "bad.pdf").write_bytes(b"not a pdf")
    lines: list[str] = []
    result = run_project(
        folder, load_settings(folder), fake_reader, console=lines.append
    )
    assert result.files == 3 and result.failed_files == 1
    assert len(result.store.records) == 3
    raw = folder / "outputs" / "raw"
    back = read_raw(raw)
    ids = [r.record_id for r in back.records]
    assert ids[:2] == ["11", "12"] and ids[2].startswith("f")  # no subject id in "bad"
    assert any(f.rule_id == "input.file_unreadable" for f in back.flags)
    assert back.file_names[back.records[0].record.file_hash] == "11.pdf"
    assert back.stamp["file_hashes"] == sorted(back.file_names)
    assert back.stamp["templates"] == {"layout_x": 1}
    text = "\n".join(lines)
    assert "records: 3" in text and "files: 3 (1 could not be read)" in text
    for secret in ("11.pdf", "bad", ".pdf", "3.05"):  # no file name or value
        assert secret not in text


def test_rerun_with_same_inputs_keeps_the_stamp(tmp_path: Path) -> None:
    folder = project(tmp_path)
    s = load_settings(folder)
    first = run_project(folder, s, fake_reader)
    assert first.rebuilt
    second = run_project(folder, s, fake_reader)
    assert not second.rebuilt
    (folder / "spiro.toml").write_text(
        '[rules]\noff = ["range.outside_typical"]\n', encoding="utf-8"
    )
    third = run_project(folder, load_settings(folder), fake_reader)
    assert third.rebuilt and "rebuilt" in " ".join(third.notices)


def test_profile_run_goes_to_runs_folder(tmp_path: Path) -> None:
    folder = project(tmp_path)
    (folder / "profiles").mkdir()
    (folder / "profiles" / "noimg.toml").write_text(
        "[image]\nchecks = false\n", encoding="utf-8"
    )
    result = run_project(
        folder, load_settings(folder, "noimg"), fake_reader, profile="noimg"
    )
    assert result.raw_dir == folder / "runs" / "noimg" / "raw"
    assert result.raw_dir.is_dir()


# --- export ----------------------------------------------------------------------------


def test_export_without_a_run_is_a_pipeline_error(tmp_path: Path) -> None:
    folder = project(tmp_path)
    with pytest.raises(PipelineError, match="spirotrace run"):
        export_project(folder, load_settings(folder))


def test_export_of_a_store_without_records_is_refused(tmp_path: Path) -> None:
    folder = project(tmp_path)
    for pdf in (folder / "reports").glob("*.pdf"):
        pdf.unlink()
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    assert (folder / "outputs" / "raw" / "stamp.json").is_file()
    with pytest.raises(PipelineError, match="no records"):
        export_project(folder, s)
    assert not (folder / "outputs" / RESOLVED_FILE).exists()


def test_export_resolves_against_events_and_derives(tmp_path: Path) -> None:
    folder = project(tmp_path)
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    back = read_raw(folder / "outputs" / "raw")
    bad = next(
        k
        for k in back.records[0].observations
        if k.parameter is P.FVC and k.column_role is R.Z
    )
    append_event(
        folder / "review",
        Event(
            "a" * 32,
            1,
            "2026-11-02T10:00:00+13:00",
            "KH",
            "11",
            bad.to_string(),
            "typed",
            "-0.3",
        ),
    )
    lines: list[str] = []
    result = export_project(folder, s, console=lines.append)
    assert result.resolved.values[bad].status == "corrected"
    assert result.resolved.events_count == 1
    assert (folder / "outputs" / RESOLVED_FILE).is_file()
    assert (folder / "outputs" / DERIVED_FILE).is_file()
    assert (folder / "outputs" / "stamp.json").is_file()
    d = result.derived.of_record("11")
    assert d["pattern"].value == "normal"
    assert (
        result.derived.of_record("12")["pattern"].value == ""
    )  # its FVC z is still an error
    text = "\n".join(lines)
    assert "events: 1 (0 orphan)" in text
    # no record has demographics, so nothing is sent to R and R is not claimed
    assert "rspiro: not run" in text and result.derived.gli_inputs == 0
    assert "corrected" in text


def test_cli_run_and_export_exit_codes(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    (folder / "mods").mkdir()
    (folder / "mods" / "fake_mod.py").write_text(
        "from test_pipeline import fake_reader as read\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    (folder / "spiro.toml").write_text(
        '[templates]\nreader = "fake_mod:read"\ndirs = ["mods"]\n', encoding="utf-8"
    )
    # 1: the gli rules did not run (no Rscript configured in the test)
    assert cli.main(["run", "--project", str(folder)]) in (0, 1)
    assert (folder / "outputs" / "raw" / "stamp.json").is_file()
    assert cli.main(["export", "--project", str(folder)]) in (0, 1)
    assert (folder / "outputs" / RESOLVED_FILE).is_file()


def test_pdf_files_is_case_insensitive_and_sorted(tmp_path: Path) -> None:
    (tmp_path / "B.PDF").write_bytes(b"x")
    (tmp_path / "a.pdf").write_bytes(b"x")
    (tmp_path / "c.txt").write_bytes(b"x")
    assert [p.name for p in pdf_files(tmp_path)] == ["a.pdf", "B.PDF"]
    assert pdf_files(tmp_path / "none") == []


# --- one file must not spoil the run ---------------------------------------------


def test_the_same_file_under_two_names_is_read_once(tmp_path: Path) -> None:
    """Two files with the same bytes gave two records with one set of observation
    keys, and one record's row came out blank with nothing said."""
    folder = project(tmp_path)
    same = (folder / "reports" / "11.pdf").read_bytes()
    (folder / "reports" / "13.pdf").write_bytes(same)
    lines: list[str] = []
    result = run_project(
        folder, load_settings(folder), fake_reader, console=lines.append
    )
    assert result.files == 3 and result.duplicate_files == 1
    by_id = {r.record_id: r for r in result.store.records}
    assert sorted(by_id) == ["11", "12", "13"]
    assert by_id["11"].observations and not by_id["13"].observations
    flags = [f for f in result.store.flags if f.record_id == "13"]
    assert [f.rule_id for f in flags] == ["input.file_duplicate_content"]
    assert flags[0].severity.value == "error" and "11" in flags[0].message
    assert len(result.store.pages) == 2  # the copy's pages are not listed twice
    assert result.store.file_names[by_id["11"].record.file_hash] == "11.pdf"
    text = "\n".join(lines)
    assert "files: 3 (0 could not be read, 1 the same as another file)" in text
    export = export_project(folder, load_settings(folder))
    assert len(export.resolved.values) == sum(
        len(r.observations) for r in result.store.records
    )
    assert cli.run_exit_code(result) == 1


def test_a_failed_image_check_marks_the_file_and_the_run_goes_on(
    tmp_path: Path, monkeypatch
) -> None:
    folder = project(tmp_path)
    real = pipeline.image_check_records
    seen: list[int] = []

    def flaky(records, pages, data, thresholds):
        seen.append(1)
        if len(seen) == 1:
            raise OSError("the page could not be drawn")
        return real(records, pages, data, thresholds)

    monkeypatch.setattr(pipeline, "image_check_records", flaky)
    lines: list[str] = []
    result = run_project(
        folder, load_settings(folder), fake_reader, console=lines.append
    )
    assert len(result.store.records) == 2 and result.stage_failures == 1
    assert all(r.observations for r in result.store.records)  # the reading is kept
    failed = [f for f in result.store.flags if f.rule_id == "input.stage_failed"]
    assert [f.record_id for f in failed] == ["11"]
    assert "image checks or second OCR failed on 1 file" in "\n".join(lines)
    assert (folder / "outputs" / "raw" / "stamp.json").is_file()


# --- a store or an export that is not whole ---------------------------------------


def test_run_stops_before_reading_when_a_raw_file_is_open_elsewhere(
    tmp_path: Path, monkeypatch
) -> None:
    from spirotrace.store import csvio
    from spirotrace.store.raw import OBSERVATIONS_FILE

    folder = project(tmp_path)
    s = load_settings(folder)
    first = run_project(folder, s, fake_reader)
    calls: list[str] = []

    def counting(path, *a, **k):
        calls.append(path.name)
        return fake_reader(path, *a, **k)

    monkeypatch.setattr(csvio, "is_locked", lambda p: p.name == OBSERVATIONS_FILE)
    with pytest.raises(PipelineError, match="open in another program"):
        run_project(folder, s, counting)
    assert calls == []  # found before the reports were read, not after
    monkeypatch.undo()
    back = read_raw(folder / "outputs" / "raw")
    assert back.stamp == first.store.stamp and len(back.records) == 2


def test_export_refuses_a_raw_store_left_half_written(tmp_path: Path) -> None:
    from spirotrace.store import write_incomplete

    folder = project(tmp_path)
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    write_incomplete(folder / "outputs" / "raw")  # what an interrupted run leaves
    with pytest.raises(PipelineError, match="not complete"):
        export_project(folder, s)


def test_export_says_when_the_settings_changed_since_the_run(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run_project(folder, load_settings(folder), fake_reader)
    lines: list[str] = []
    same = export_project(folder, load_settings(folder), console=lines.append)
    assert same.stale == [] and not any("NOTE" in x for x in lines)
    (folder / "spiro.toml").write_text(
        '[rules]\noff = ["range.outside_typical"]\n', encoding="utf-8"
    )
    lines.clear()
    changed = export_project(folder, load_settings(folder), console=lines.append)
    assert len(changed.stale) == 1 and "spiro.toml has changed" in lines[0]


def test_export_says_when_the_code_changed_since_the_run(
    tmp_path: Path, monkeypatch
) -> None:
    folder = project(tmp_path)
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    monkeypatch.setattr(pipeline, "code_version", lambda: "9.9.9+later")
    result = export_project(folder, s)
    assert len(result.stale) == 1 and "9.9.9+later" in result.stale[0]


def _one_event(folder: Path) -> None:
    back = read_raw(folder / "outputs" / "raw")
    key = next(iter(back.records[0].observations))
    append_event(
        folder / "review",
        Event(
            "a" * 32,
            1,
            "2026-11-02T10:00:00+13:00",
            "KH",
            "11",
            key.to_string(),
            "as_read",
            "",
        ),
    )


def test_a_reviewer_file_that_cannot_be_read_stops_export_before_it_writes(
    tmp_path: Path,
) -> None:
    folder = project(tmp_path)
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    _one_event(folder)
    path = folder / "review" / "events_KH.csv"
    path.write_text(
        path.read_text(encoding="utf-8") + "SECRET77,x7,,KH,11\n", encoding="utf-8"
    )
    with pytest.raises(PipelineError) as err:
        export_project(folder, s)
    message = str(err.value)
    assert "row 3" in message and "nothing was exported" in message
    for secret in ("SECRET77", "x7", "KH", "events_KH"):  # no cell, no initials
        assert secret not in message
    assert not (folder / "outputs" / RESOLVED_FILE).exists()


def test_the_outputs_stamp_is_written_last_and_only_for_a_whole_export(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    from spirotrace.export import DATASET_WIDE_FILE

    folder = project(tmp_path)
    s = load_settings(folder)
    run_project(folder, s, fake_reader)
    stamp = folder / "outputs" / "stamp.json"

    def fails(*a, **k):
        assert json.loads(stamp.read_text(encoding="utf-8"))["complete"] is False
        raise RuntimeError("the workbook step failed")

    monkeypatch.setattr(pipeline, "export_dataset", fails)
    with pytest.raises(RuntimeError):
        export_project(folder, s)
    assert json.loads(stamp.read_text(encoding="utf-8"))["complete"] is False
    monkeypatch.undo()
    export_project(folder, s)
    assert "complete" not in json.loads(stamp.read_text(encoding="utf-8"))

    # a dataset file open in Excel: said first, counted, and no stamp vouches for it
    wide = folder / "outputs" / DATASET_WIDE_FILE
    original = Path.write_bytes

    def locked(self: Path, data: bytes) -> int:
        if self == wide:
            raise PermissionError("open in Excel")
        return original(self, data)

    monkeypatch.setattr(Path, "write_bytes", locked)
    lines: list[str] = []
    result = export_project(folder, s, console=lines.append)
    assert result.locked == 1 and lines[0].startswith("NOT UPDATED: 1 output file")
    assert json.loads(stamp.read_text(encoding="utf-8"))["complete"] is False
