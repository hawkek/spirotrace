"""export: column names, the wide table and its blanking rule, the long and status
files, the free-text file, the dictionary, the QC report tables and HTML, and the
end-to-end export through the pipeline with the share/ files guarded."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from checks_helpers import P, R, cells, run
from openpyxl import load_workbook

from spirotrace.config import default_settings
from spirotrace.derive import derive_records
from spirotrace.export import (
    DATASET_WIDE_FILE,
    DICTIONARY_FILE,
    FREE_TEXT_FILE,
    KEY_WORKBOOK_FILE,
    QC_REPORT_FILE,
    STATUS_LONG_FILE,
    VALUES_LONG_FILE,
    WORKBOOK_FILE,
    build_dataset,
    build_tables,
    column_name,
    dictionary_rows,
    export_dataset,
    is_key_derived,
    render_html,
    strip_box_svg,
    summary_lines,
)
from spirotrace.export.qc_report import session_effort
from spirotrace.model import ObservationKey, Page, TextSource
from spirotrace.privacy import MASK, QC_SUMMARY_FILE, VARIABLE_SUMMARY_FILE
from spirotrace.resolve import merge_events, resolve_records
from spirotrace.rspiro import GliRange
from spirotrace.store import Event, RawStore, ReadRecord, read_rows

HASH = "ab" * 32
LAYOUT = "layout_x"

SPEC = {
    (P.FEV1, R.PRE): "3.05",
    (P.FVC, R.PRE): "3.70",
    (P.FEV1_FVC, R.PRE): "82",
    (P.FEV1, R.Z): "-0.50",
    (P.FVC, R.Z): "x",
    (P.FEV1_FVC, R.Z): "-0.10",
    (P.FEV1, R.TRIAL, 1): "3.05",
    (P.FEV1, R.TRIAL, 2): "3.05",
    (P.FEV1, R.TRIAL, 3): "2.98",
    (P.FEV1, R.TREND): "3.00",
    (P.AGE, R.MEASURED): "40",
    (P.SEX, R.MEASURED): "Female",
    (P.TECHNICAL_COMMENTS, R.MEASURED): "Patient coughed on trial 2.",
    (P.DEVICE_SERIAL, R.MEASURED): "SN-1234",
    (P.AGE, R.MEASURED, 1, 2): "40",  # the same header field on page 2 (decision 3)
}


def key(p, r, pos=1, page=1):
    return ObservationKey(HASH, page, LAYOUT, p, r, pos)


def ev(seq, action, value="", k=None, reviewer="KH"):
    return Event(
        f"{seq:032x}",
        seq,
        f"2026-11-02T10:{seq:02d}:00+13:00",
        reviewer,
        "11",
        (k or key(P.FVC, R.Z)).to_string(),
        action,
        value,
        shown_at=f"2026-11-02T10:{seq:02d}:00+13:00",
        elapsed_ms=4000,
        note="n" if action == "exclude" else "",
    )


def pipeline_objects(events=(), spec=None, prepare=None):
    rec = cells(SPEC if spec is None else spec)
    if prepare is not None:
        prepare(rec)
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(rec),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events(list(events)), s)
    derived = derive_records(resolved, s)
    return store, resolved, derived


# --- naming and the wide table -----------------------------------------------------


def test_column_names() -> None:
    assert column_name(key(P.FEV1, R.PRE)) == "FEV1_pre"
    assert column_name(key(P.FEV1, R.POST_PCTPRED)) == "FEV1_post_pctpred"
    assert column_name(key(P.FEV1, R.TRIAL, 2)) == "FEV1_trial_2"
    assert column_name(key(P.FEV1, R.POST_TRIAL, 3)) == "FEV1_post_trial_3"
    assert column_name(key(P.TLC, R.MEASURED)) == "TLC_measured"
    assert column_name(key(P.AGE, R.MEASURED)) == "age_measured"
    # a second column of one kind on the page (the second Z-Score column)
    assert column_name(key(P.FEV1, R.Z)) == "FEV1_z"
    assert column_name(key(P.FEV1, R.Z, 2)) == "FEV1_z_2"


def test_second_z_column_has_its_own_name_everywhere() -> None:
    # some reports print a second Z-Score column (another reference equation); it
    # shared the first z's name, so the wide table kept only the first
    rec = cells({**SPEC, (P.FEV1, R.Z, 2): "-0.80"})
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(rec),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events([]), s)
    d = build_dataset(store, resolved, derive_records(resolved, s))
    row = d.wide_rows[0]
    assert row["FEV1_z"] == "-0.5" and row["FEV1_z_2"] == "-0.8"
    assert d.wide_columns.index("FEV1_z_2") == d.wide_columns.index("FEV1_z") + 1
    long_names = [r["name"] for r in d.values_long]
    assert long_names.count("FEV1_z") == 1 and long_names.count("FEV1_z_2") == 1
    entry = {r["name"]: r for r in dictionary_rows(d, 1) if r["section"] == "column"}
    assert entry["FEV1_z_2"]["display_position"] == "2"
    assert "second column of this kind" in entry["FEV1_z_2"]["description"]
    assert entry["FEV1_z"]["display_position"] == ""


def test_wide_table_blanks_by_the_derive_rule_with_reasons() -> None:
    store, resolved, derived = pipeline_objects()
    d = build_dataset(store, resolved, derived)
    row = d.wide_rows[0]
    assert (
        row["record_id"] == "11" and row["layout"] == LAYOUT and row["pages"] == "1 2"
    )
    assert row["FEV1_pre"] == "3.05" and row["FEV1_FVC_pre"] == "0.820"
    assert row["FVC_z"] == ""  # not a number: open error
    assert row["age_measured"] == "40"  # page 1 wins over page 2
    assert "FEV1_trend_1" not in row and "FEV1_trial_2" in row
    assert (
        "technical_comments_measured" not in row and "device_serial_measured" not in row
    )
    assert row["pattern"] == "" and row["n_open_errors"] == "1"
    reasons = {(r["name"], r["reason"]) for r in d.status_long}
    assert ("FVC_z", "open error") in reasons and ("pattern", "not computed") in reasons
    assert d.wide_columns[:6] == [
        "record_id",
        "layout",
        "pages",
        "n_open_errors",
        "n_open_checks",
        "n_corrected",
    ]
    assert (
        d.wide_columns.index("FEV1_pre")
        < d.wide_columns.index("FVC_pre")
        < d.wide_columns.index("age_measured")
    )


def test_correction_fills_the_cell_and_derives() -> None:
    store, resolved, derived = pipeline_objects([ev(1, "typed", "-0.3")])
    d = build_dataset(store, resolved, derived)
    row = d.wide_rows[0]
    assert (
        row["FVC_z"] == "-0.3"
        and row["pattern"] == "normal"
        and row["n_corrected"] == "1"
    )


def test_sex_and_smoking_are_written_in_one_letter_case() -> None:
    # the two report types print these in different case ("female" and "Female",
    # "FORMER" and "Former"), which split one category in two for every reader
    rec = cells(
        {**SPEC, (P.SEX, R.MEASURED): "female", (P.SMOKER, R.MEASURED): "FORMER"}
    )
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(rec),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events([]), s)
    d = build_dataset(store, resolved, derive_records(resolved, s))
    row = d.wide_rows[0]
    assert row["sex_measured"] == "Female" and row["smoker_measured"] == "Former"
    long = {r["name"]: r for r in d.values_long}
    # the long file agrees with the wide table and keeps what was printed beside it
    assert long["sex_measured"]["value"] == "Female"
    assert long["sex_measured"]["raw_text"] == "female"
    assert long["smoker_measured"]["value"] == "Former"
    assert long["smoker_measured"]["raw_text"] == "FORMER"
    # the resolved value itself is untouched: only the dataset's spelling changes
    assert resolved.values[key(P.SEX, R.MEASURED)].resolved.parsed_text == "female"
    entry = {r["name"]: r for r in dictionary_rows(d, 1) if r["section"] == "column"}
    assert "one letter case" in entry["sex_measured"]["description"]
    assert "one letter case" in entry["smoker_measured"]["description"]


def test_long_free_text_and_site_identifiers() -> None:
    store, resolved, derived = pipeline_objects()
    d = build_dataset(store, resolved, derived)
    names = {r["name"] for r in d.values_long}
    assert "FEV1_trend_1" in names and "age_measured" in names
    assert not any(
        r["name"].startswith(("technical_comments", "device_serial"))
        for r in d.values_long
    )
    ft = {r["parameter"]: r["raw_text"] for r in d.free_text}
    assert (
        ft["technical_comments"].startswith("Patient")
        and ft["device_serial"] == "SN-1234"
    )
    both_pages = [r for r in d.values_long if r["name"] == "age_measured"]
    assert sorted(r["page"] for r in both_pages) == ["1", "2"]


def test_a_confirmed_value_is_in_the_dataset_with_its_open_error_counted() -> None:
    spec = {
        **SPEC,
        (P.FVC, R.Z): "-0.30",
        (P.FVC, R.TRIAL, 1): "2.69",
        (P.FVC, R.TRIAL, 2): "2.59",
        (P.FVC, R.TRIAL, 3): "2.61",
    }
    best = key(P.FVC, R.TRIAL, 1)

    def dataset(events):
        rec = cells(spec)
        store = RawStore(
            records=[
                ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))
            ],
            pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
            flags=run(rec),
            file_names={HASH: "11.pdf"},
        )
        s = default_settings()
        resolved = resolve_records(store, merge_events(events), s)
        derived = derive_records(resolved, s)
        return store, resolved, derived, build_dataset(store, resolved, derived)

    *_, before = dataset([])
    assert before.wide_rows[0]["FVC_trial_1"] == ""
    assert ("FVC_trial_1", "open error") in {
        (r["name"], r["reason"]) for r in before.status_long
    }
    store, resolved, derived, after = dataset([ev(1, "as_read", k=best)])
    row = after.wide_rows[0]
    # the reviewer read the page: the printed value is in the dataset, and the
    # error the report itself breaks is still counted against the record
    assert row["FVC_trial_1"] == "2.69"
    assert row["n_open_errors"] == before.wide_rows[0]["n_open_errors"] != "0"
    assert "FVC_trial_1" not in {r["name"] for r in after.status_long}
    long = next(r for r in after.values_long if r["name"] == "FVC_trial_1")
    assert long["value"] == "2.69" and long["status"] == "confirmed"
    t = build_tables(store, resolved, derived, after, [], [], "", "")
    kept = [r for r in t.reading[1] if r["item"] == "kept on confirmation"]
    assert {(r["category"], r["n"]) for r in kept} >= {
        ("consistency.best_among_trials", "1")
    }
    comp = {r["variable"]: r for r in t.completeness[1]}
    assert comp["FVC_trial_1"]["n_read"] == "1"
    assert comp["FVC_trial_1"]["n_confident"] == "0"  # in the dataset, not confident
    assert ("resting on an open error kept on confirmation", "0") in {
        (r["category"], r["n"]) for r in t.derived[1]
    }
    assert any(line.startswith("kept on confirmation") for line in summary_lines(t))


# --- dictionary ----------------------------------------------------------------------


def test_gli_global_columns_are_in_the_dataset_and_described() -> None:
    spec = {
        **SPEC,
        (P.FVC, R.Z): "-0.30",
        (P.HEIGHT, R.MEASURED): "170",
        (P.REFERENCE_SPIROMETRY, R.MEASURED): "GLI 2012 Caucasian",
    }
    rec = cells(spec)
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(rec),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events([]), s)
    results = {
        ("11|pre", name): GliRange(
            3.2, 3.2, 2.5, 2.5, -0.4, -0.4, 0.1, 0.1,
            predgl_min=3.0, llngl_min=2.4,
        )
        for name in ("FEV1", "FVC", "FEV1FVC")
    }  # fmt: skip
    d = build_dataset(store, resolved, derive_records(resolved, s, gli_results=results))
    row = d.wide_rows[0]
    assert row["gli_FEV1_pre_z"] == "-0.40" and row["gli_global_FEV1_pre_z"] == "0.10"
    assert row["gli_global_FEV1_pre_lln"] == "2.400"
    assert row["pattern_gli_global"] == "normal"
    cols = d.wide_columns
    # the fixed-name patterns sit together; the GLI global set follows the GLI-2012 set
    assert cols.index("pattern_gli_global") == cols.index("pattern_gli") + 1
    assert cols.index("gli_FVC_pre_z") < cols.index("gli_global_FEV1_pre_z")
    entry = {r["name"]: r for r in dictionary_rows(d, 1) if r["section"] == "column"}
    described = entry["gli_global_FEV1_pre_z"]
    assert described["kind"] == "number"
    assert "GLI global (race-neutral, 2022) z-score" in described["description"]
    assert "no ethnic group" in described["description"]
    assert "race-neutral" in entry["pattern_gli_global"]["description"]
    assert "race-neutral" not in entry["gli_FEV1_pre_z"]["description"]


def test_dictionary_describes_every_column_and_every_rule() -> None:
    store, resolved, derived = pipeline_objects()
    d = build_dataset(store, resolved, derived)
    rows = dictionary_rows(d, 1)
    by_name = {(r["section"], r["name"]): r for r in rows}
    assert set(d.wide_columns) <= {n for s, n in by_name if s == "column"}
    trial = by_name[("column", "FEV1_trial_2")]
    assert (
        "position 1 is the Best column" in trial["description"]
        and trial["display_position"] == "2"
    )
    ratio = by_name[("column", "FEV1_FVC_pre")]
    assert ratio["stored_form"] == "fraction" and ratio["kind"] == "number"
    assert by_name[("column", "FVC_z")]["n_blank"] == "1"
    assert by_name[("column", "pattern")]["source"] == "derived"
    assert ("rule", "range.outside_possible") in by_name
    assert by_name[("rule", "range.outside_possible")]["kind"] == "range"
    assert all(r["description"] for r in rows)


# --- QC report ----------------------------------------------------------------------


def test_qc_tables_and_html(tmp_path: Path) -> None:
    events = [ev(1, "typed", "-0.3"), ev(2, "as_read", "", key(P.FEV1, R.PRE))]
    store, resolved, derived = pipeline_objects(events)
    d = build_dataset(store, resolved, derived)
    sessions = [
        {
            "session_id": "s",
            "reviewer": "KH",
            "started": "2026-11-02T10:00:00+13:00",
            "ended": "2026-11-02T10:30:00+13:00",
            "answers": "2",
        }
    ]
    t = build_tables(store, resolved, derived, d, events, sessions, "", "")
    run_ = dict(t.run)
    assert run_["records"] == "1" and run_["records: layout_x"] == "1"
    by_rule = {r["rule_id"]: r for r in t.flags_by_rule[1]}
    assert (
        by_rule["ocr.not_a_number"]["answered"] == "1"
        and by_rule["ocr.not_a_number"]["value_changed"] == "1"
    )
    assert by_rule["ocr.not_a_number"]["cleared"] == "1"
    effort = dict(t.effort)
    assert (
        effort["reviewer 1: answers"] == "2"
        and effort["reviewer 1: wall-clock minutes (sessions)"] == "30.0"
    )
    # the first answered value was shown at 10:01: review time runs from there
    assert (
        effort["reviewer 1: review minutes (first value shown to session end)"]
        == "29.0"
    )
    assert effort["sessions with no answers"] == "0"
    assert effort["answers outside any recorded session"] == "0"
    assert "KH" not in str(t.effort)
    comp = {(r["variable"], r["layout"]): r for r in t.completeness[1]}
    assert comp[("FVC_z", LAYOUT)]["n_corrected"] == "1"
    dist = {r["name"]: r for r in t.distributions[1]}
    assert dist["FEV1_pre"]["n"] == "1" and dist["FEV1_pre"]["median"] == "3.05"
    html = render_html(t)
    assert "<svg" in html and "FEV1_pre" in html and "KH" not in html
    assert "3.05" in html  # values appear: the file is named _CONTAINS_DATA
    lines = summary_lines(t)
    assert any(line.startswith("records: 1") for line in lines)
    assert not any("3.05" in line or "KH" in line for line in lines)


def at(seq, shown, answered, reviewer="KH", source="app"):
    day = "2026-11-02T"
    return replace(
        ev(seq, "as_read", reviewer=reviewer),
        shown_at=f"{day}{shown}+13:00" if shown else "",
        time=f"{day}{answered}+13:00",
        source=source,
    )


def session(reviewer, started, ended):
    day = "2026-11-02T"
    return {
        "session_id": f"{reviewer}{started}",
        "reviewer": reviewer,
        "started": f"{day}{started}+13:00",
        "ended": f"{day}{ended}+13:00",
        "answers": "",
    }


def test_review_minutes_run_from_the_first_value_shown_in_a_session() -> None:
    # a session's own start can lie minutes before the queue was on screen (the
    # app was still opening): that wait is not review time
    events = [
        at(1, "09:15:00", "09:16:00"),
        at(2, "09:20:00", "09:21:00"),
        at(3, "11:00:30", "11:01:00"),
        at(4, "", "13:00:00"),  # its session wrote no row (the window was closed)
        at(5, "", "14:00:00", source="sheet"),  # not an answer given in the app
        at(6, "14:50:00", "15:05:00"),  # shown in a tab left open from before
        at(7, "09:02:00", "09:03:00", reviewer="AB"),
    ]
    sessions = [
        session("KH", "09:00:00", "10:00:00"),  # 45 minutes from 09:15
        session("KH", "11:00:00", "11:30:00"),  # 29.5
        session("KH", "12:00:00", "12:10:00"),  # no answers: none
        session("KH", "15:00:00", "15:20:00"),  # 20: never before its own start
        session("AB", "09:00:00", "09:10:00"),  # 8, and KH's answers are not AB's
    ]
    effort = session_effort(events, sessions)
    assert effort.review_minutes == {"KH": 94.5, "AB": 8.0}
    assert effort.sessions_without_answers == 1
    assert effort.answers_outside_sessions == 1


def test_an_answer_without_its_shown_time_counts_from_the_answer() -> None:
    events = [at(1, "", "09:30:00"), at(2, "09:40:00", "09:45:00")]
    effort = session_effort(events, [session("KH", "09:00:00", "10:00:00")])
    assert effort.review_minutes == {"KH": 30.0}
    # a session row that cannot be read as times is left out, as before
    bad = {**session("KH", "09:00:00", "10:00:00"), "ended": "soon"}
    assert session_effort(events, [bad]).review_minutes == {}


def test_strip_box_svg_handles_one_value_and_many() -> None:
    assert strip_box_svg([]) == ""
    one = strip_box_svg([2.5])
    assert one.count("<circle") == 1 and "<rect" in one
    many = strip_box_svg([1.0, 2.0, 3.0, 4.0, 10.0])
    assert many.count("<circle") == 5


# --- end to end ------------------------------------------------------------------------


def test_export_dataset_writes_outputs_and_guarded_share(tmp_path: Path) -> None:
    events = [ev(1, "typed", "-0.3")]
    store, resolved, derived = pipeline_objects(events)
    out, share = tmp_path / "outputs", tmp_path / "share"
    notices: list[str] = []
    files = export_dataset(
        out, share, store, resolved, derived, events, [], notice=notices.append
    )
    for name in (
        VALUES_LONG_FILE,
        DATASET_WIDE_FILE,
        STATUS_LONG_FILE,
        FREE_TEXT_FILE,
        DICTIONARY_FILE,
        WORKBOOK_FILE,
        KEY_WORKBOOK_FILE,
        QC_REPORT_FILE,
    ):
        assert (out / name).is_file(), name
    assert files.masked_cells == 0, "a writer leaked a token the guard had to mask"
    summary = (share / QC_SUMMARY_FILE).read_text(encoding="utf-8")
    assert MASK not in summary
    for secret in ("3.05", "11.pdf", "SN-1234", "Patient", "KH"):
        assert secret not in summary, secret
    var = read_rows(share / VARIABLE_SUMMARY_FILE)
    assert any(r["variable"] == "FEV1_pre" and r["n_read"] == "1" for r in var)
    assert "record_id" not in var[0]
    wb = load_workbook(out / WORKBOOK_FILE)
    assert wb.sheetnames == ["Data", "Status", "Dictionary", "Derived"]
    data = wb["Data"]
    header = [c.value for c in data[1]]
    assert header[:3] == ["record_id", "layout", "pages"]
    assert data.cell(row=2, column=header.index("FEV1_pre") + 1).value == 3.05
    wide = read_rows(out / DATASET_WIDE_FILE)
    assert wide[0]["FVC_z"] == "-0.3"


# --- the key-values workbook -------------------------------------------------------


def test_key_workbook_keeps_one_result_per_measure(tmp_path: Path) -> None:
    spec = {
        **SPEC,
        (P.FEV1, R.Z, 2): "-0.80",
        (P.FEV1, R.PREDICTED): "3.40",
        (P.FEV1, R.LLN): "2.60",
        (P.RV_TLC, R.ULN): "0.45",
    }
    rec = cells(spec)
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(rec),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events([]), s)
    derived = derive_records(resolved, s)
    out = tmp_path / "outputs"
    export_dataset(out, tmp_path / "share", store, resolved, derived, [], [])
    wb = load_workbook(out / KEY_WORKBOOK_FILE)
    assert wb.sheetnames == ["Read me", "Key values", "Dictionary"]
    data = wb["Key values"]
    header = [c.value for c in data[1]]
    assert header[:5] == [
        "record_id",
        "layout",
        "n_open_errors",
        "n_open_checks",
        "n_corrected",
    ]
    # the result of each measure with its limits and z-score, and what is
    # worked out from them
    for name in (
        "age_measured",
        "sex_measured",
        "FEV1_pre",
        "FEV1_lln",
        "FEV1_z",
        "RV_TLC_uln",
        "fev1_severity",
    ):
        assert name in header, name
    # not a single trial, a second column of one kind, a predicted value, the
    # page numbers, or a column no record has a value in (FVC_z read as "x")
    for name in (
        "pages",
        "FEV1_trial_1",
        "FEV1_trial_2",
        "FEV1_z_2",
        "FEV1_predicted",
        "FVC_z",
    ):
        assert name not in header, name
    assert "FVC_z" in [c.value for c in load_workbook(out / WORKBOOK_FILE)["Data"][1]]
    full = [c.value for c in load_workbook(out / WORKBOOK_FILE)["Data"][1]]
    assert [n for n in full if n in header] == header  # same names, same order
    assert data.cell(row=2, column=header.index("FEV1_pre") + 1).value == 3.05
    assert data.cell(row=2, column=header.index("FEV1_FVC_pre") + 1).value == 0.82
    assert data.max_row == 2


def test_key_workbook_explains_every_column_and_nothing_else(tmp_path: Path) -> None:
    store, resolved, derived = pipeline_objects()
    out = tmp_path / "outputs"
    export_dataset(out, tmp_path / "share", store, resolved, derived, [], [])
    wb = load_workbook(out / KEY_WORKBOOK_FILE)
    header = [c.value for c in wb["Key values"][1]]
    rows = list(wb["Dictionary"].iter_rows(values_only=True))
    assert rows[0][:2] == ("name", "description")
    assert [r[0] for r in rows[1:]] == header
    assert all(r[1] for r in rows[1:]), "a column without a description"
    ratio = next(r for r in rows[1:] if r[0] == "FEV1_FVC_pre")
    assert "fraction" in ratio


def test_key_workbook_read_me_holds_no_value(tmp_path: Path) -> None:
    store, resolved, derived = pipeline_objects()
    store.stamp["code_version"] = "0.0.0+abc1234"
    out = tmp_path / "outputs"
    export_dataset(out, tmp_path / "share", store, resolved, derived, [], [])
    sheet = load_workbook(out / KEY_WORKBOOK_FILE)["Read me"]
    text = " ".join(str(c.value) for row in sheet for c in row if c.value)
    for needed in (
        "One row per record",
        "fraction",
        "blank",
        "0.0.0+abc1234",
        "1 record",
    ):
        assert needed in text, needed
    for secret in ("3.05", "11.pdf", "SN-1234", "Patient", "Female"):
        assert secret not in text, secret


def test_recalculated_columns_in_the_key_workbook_are_the_z_scores() -> None:
    assert is_key_derived("pattern") and is_key_derived("bdr_fev1_pct_pred")
    assert is_key_derived("gli_FEV1_pre_z") and is_key_derived("gli_global_FVC_pre_z")
    assert not is_key_derived("gli_FEV1_pre_lln")
    assert not is_key_derived("gli_global_FEV1_pre_pctpred")


# --- QC counts that must agree with the dataset --------------------------------------


def tables_of(events=(), spec=None, prepare=None):
    store, resolved, derived = pipeline_objects(events, spec, prepare)
    d = build_dataset(store, resolved, derived)
    return d, build_tables(store, resolved, derived, d, list(events), [], "", "")


def test_yield_counts_a_correction_to_any_value_the_flag_names() -> None:
    """FEV1 above FVC names both; the reviewer corrects FVC, the second. Yield
    looked at the first value only and read 0 %."""
    spec = {**SPEC, (P.FVC, R.PRE): "2.70", (P.FEV1_FVC, R.PRE): "113"}
    second = key(P.FVC, R.PRE)
    store, *_ = pipeline_objects((), spec)
    rule = next(
        f.rule_id for f in store.flags if len(f.keys) > 1 and f.keys[0] != second
        and second in f.keys
    )  # fmt: skip
    _, t = tables_of([ev(1, "typed", "3.70", second)], spec)
    row = {r["rule_id"]: r for r in t.flags_by_rule[1]}[rule]
    assert (row["answered"], row["value_changed"], row["kept"]) == ("1", "1", "0")
    assert row["yield_pct"] == "100"
    # confirmed as read on one value and nothing changed: kept
    _, t = tables_of([ev(1, "as_read", "", second)], spec)
    row = {r["rule_id"]: r for r in t.flags_by_rule[1]}[rule]
    assert (row["value_changed"], row["kept"]) == ("0", "1")


def test_a_field_read_on_two_pages_counts_once_in_the_qc_tables() -> None:
    d, t = tables_of()  # SPEC holds age on pages 1 and 2
    assert len(d.wide_rows) == 1
    comp = {(r["variable"], r["layout"]): r for r in t.completeness[1]}
    assert comp[("age_measured", LAYOUT)]["n_applicable"] == "1"
    dist = {r["name"]: r for r in t.distributions[1]}
    assert dist["age_measured"]["n"] == "1"


def test_a_value_not_found_counts_as_expected_and_not_read() -> None:
    """A place for a value the reader did not find dropped out of completeness:
    the variable read 100 % complete with the value missing."""
    from spirotrace.layouts import ReadingCondition, build_observation
    from spirotrace.layouts import conditions as cond

    height = key(P.HEIGHT, R.MEASURED)

    def place(rec) -> None:
        rid = rec.record.record_id
        rec.observations[height] = build_observation(
            height, rid, 1, "", None, not_on_page=True
        ).observation
        rec.conditions.append(
            ReadingCondition(rid, 1, height, cond.FIELD_NOT_LOCATED, "height")
        )

    _, t = tables_of((), None, place)
    comp = {(r["variable"], r["layout"]): r for r in t.completeness[1]}
    row = comp[("height_measured", LAYOUT)]
    assert (row["n_applicable"], row["n_read"], row["n_confident"]) == ("1", "0", "0")
    # typed in: read and counted
    _, t = tables_of([ev(1, "typed", "172.5", height)], None, place)
    comp = {(r["variable"], r["layout"]): r for r in t.completeness[1]}
    row = comp[("height_measured", LAYOUT)]
    assert (row["n_applicable"], row["n_read"]) == ("1", "1")


def test_n_blank_counts_every_blank_cell_of_the_column() -> None:
    """A column only some reports print showed n_blank 0 with most cells blank."""
    from spirotrace.export import dictionary_rows

    a = cells(SPEC, "11")
    b = cells({(P.FEV1, R.PRE): "2.10"}, "12")  # prints no age, no FVC z ...
    store = RawStore(
        records=[
            ReadRecord(r.record, dict(r.observations), list(r.conditions))
            for r in (a, b)
        ],
        pages=[Page(HASH, 1, "summary", 1, 40, 0, 0.0, 0.2, TextSource.TEXT_LAYER)],
        flags=run(a, b),
        file_names={HASH: "11.pdf"},
    )
    s = default_settings()
    resolved = resolve_records(store, merge_events([]), s)
    d = build_dataset(store, resolved, derive_records(resolved, s))
    rows = {r["name"]: r for r in dictionary_rows(d, 2) if r["section"] == "column"}
    for name in ("age_measured", "FEV1_pre", "FVC_z"):
        blank = sum(1 for w in d.wide_rows if w[name] == "")
        assert rows[name]["n_blank"] == str(blank), name
    assert rows["age_measured"]["n_blank"] == "1"


# --- numbers as printed ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("param", "role", "raw", "expected"),
    [
        (P.FEV1, R.PRE, "3.05", "3.05"),
        (P.FEV1, R.PRE, "3.50", "3.5"),  # the float; raw_text keeps the printed form
        (P.BAROMETRIC_PRESSURE, R.MEASURED, "1013.257", "1013.257"),
        (P.FEV1, R.Z, "-0.00", "0"),
        (P.FEV1_FVC, R.PRE, "82", "0.820"),
        (P.FEV1_FVC, R.PRE, "71.25", "0.7125"),  # not rounded to 0.713
        (P.FEV1_FVC, R.LLN, "0.7005", "0.7005"),
    ],
)
def test_numbers_keep_every_digit_that_was_read(param, role, raw, expected) -> None:
    from spirotrace.export.dataset import format_value

    k = key(param, role)
    _store, resolved, _ = pipeline_objects((), {(param, role): raw})
    assert format_value(resolved.values[k]) == expected


def test_large_and_small_numbers_are_not_written_as_exponents() -> None:
    from spirotrace.export.dataset import format_value

    k = key(P.FEV1, R.PRE)
    _, resolved, _ = pipeline_objects((), {(P.FEV1, R.PRE): "3.05"})
    rv = resolved.values[k]
    for number, text in ((1234567.0, "1234567"), (0.000012, "0.000012")):
        big = replace(rv, resolved=replace(rv.resolved, parsed_value=number))
        assert format_value(big) == text
