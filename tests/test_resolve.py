"""resolve: event merge (seam 4), applying events, statuses, the rerun and
flags_resolved. Synthetic records from checks_helpers."""

from __future__ import annotations

import pytest
from checks_helpers import P, R, cells, run

from spirotrace.config import default_settings
from spirotrace.model import ObservationKey, ReadMethod, ValueState
from spirotrace.resolve import (
    STATUSES,
    apply_event,
    live_events,
    merge_events,
    resolve_records,
)
from spirotrace.rspiro import GliRange
from spirotrace.store import Event, RawStore, ReadRecord

HASH = "ab" * 32
LAYOUT = "layout_x"


def key(p=P.FEV1, r=R.PRE, pos=1, page=1) -> ObservationKey:
    return ObservationKey(HASH, page, LAYOUT, p, r, pos)


def ev(
    seq: int,
    action: str,
    value: str = "",
    reviewer: str = "KH",
    k: ObservationKey | None = None,
    time: str | None = None,
) -> Event:
    return Event(
        f"{seq:032x}",
        seq,
        time or f"2026-11-02T10:{seq:02d}:00+13:00",
        reviewer,
        "11",
        (k or key()).to_string(),
        action,
        value,
        note="not this test" if action == "exclude" else "",
    )


def store_of(spec: dict) -> RawStore:
    rec = cells(spec)
    flags = run(rec)
    return RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        flags=flags,
        file_names={HASH: "11.pdf"},
    )


DEMO = {
    (P.AGE, R.MEASURED): "40",
    (P.HEIGHT, R.MEASURED): "170",
    (P.SEX, R.MEASURED): "Female",
    (P.REFERENCE_SPIROMETRY, R.MEASURED): "GLI 2012 Caucasian",
}
CONSISTENT = {
    (P.FEV1, R.PRE): "3.05",
    (P.FVC, R.PRE): "3.70",
    (P.FEV1_FVC, R.PRE): "0.824",
    (P.FEV1, R.Z): "-0.50",
    (P.FEV1, R.LLN): "2.60",
}


# --- merge ------------------------------------------------------------------------


def test_latest_wins_within_one_reviewer() -> None:
    m = merge_events([ev(1, "typed", "3.00"), ev(2, "typed", "3.05")])
    assert m.settled(key().to_string()).value == "3.05"
    assert m.count == 2 and not m.disagreements


def test_same_time_breaks_the_tie_by_sequence() -> None:
    t = "2026-11-02T10:00:00+13:00"
    m = merge_events([ev(2, "typed", "3.05", time=t), ev(1, "typed", "3.00", time=t)])
    assert m.settled(key().to_string()).value == "3.05"


def test_withdraw_retracts_only_that_reviewers_answer() -> None:
    m = merge_events(
        [ev(1, "typed", "3.05"), ev(2, "as_read", "", reviewer="AB"), ev(3, "withdraw")]
    )
    assert m.settled(key().to_string()).reviewer == "AB"
    assert m.reviewers_of(key().to_string()) == ("AB",)
    assert (
        merge_events([ev(1, "typed", "3.05"), ev(2, "withdraw")]).settled(
            key().to_string()
        )
        is None
    )


def test_reviewers_disagreeing_are_listed_not_settled() -> None:
    m = merge_events([ev(1, "typed", "3.05"), ev(2, "typed", "3.50", reviewer="AB")])
    assert key().to_string() in m.disagreements
    assert m.settled(key().to_string()) is None
    agree = merge_events(
        [ev(1, "typed", "3.05"), ev(2, "typed", " 3.05", reviewer="AB")]
    )
    assert not agree.disagreements


# --- apply -------------------------------------------------------------------------


def obs(spec: dict | None = None):
    rec = cells(spec or {(P.FEV1, R.PRE): "3.05"})
    return rec.observations[key()]


@pytest.mark.parametrize(
    ("action", "value", "state", "status", "parsed"),
    [
        ("as_read", "", ValueState.VALUE, "confirmed", 3.05),
        ("typed", "3.50", ValueState.VALUE, "corrected", 3.5),
        ("typed", "3.05", ValueState.VALUE, "confirmed", 3.05),
        ("typed", "3,05", ValueState.VALUE, "confirmed", 3.05),
        ("typed", "-", ValueState.DASH, "corrected", None),
        ("not_readable", "", ValueState.UNREADABLE, "unreadable", None),
        ("empty", "", ValueState.EMPTY, "corrected", None),
        ("dash", "", ValueState.DASH, "corrected", None),
        ("exclude", "", ValueState.VALUE, "excluded", 3.05),
    ],
)
def test_apply_event(action, value, state, status, parsed) -> None:
    new, st = apply_event(obs(), ev(1, action, value))
    assert (new.value_state, st, new.parsed_value) == (state, status, parsed)
    if action not in ("as_read", "exclude"):
        assert new.read_method is ReadMethod.MANUAL
    assert new.key == key() and new.bbox == obs().bbox


def test_typed_ratio_is_stored_as_a_fraction() -> None:
    o = cells({(P.FEV1_FVC, R.PRE): "0.82"}).observations[key(P.FEV1_FVC)]
    new, st = apply_event(o, ev(1, "typed", "78%", k=key(P.FEV1_FVC)))
    assert (new.parsed_value, st, new.printed_form.value) == (
        0.78,
        "corrected",
        "percent",
    )


def test_struck_keeps_the_value_and_sets_the_flag() -> None:
    new, st = apply_event(obs(), ev(1, "struck", ""))
    assert new.struck and new.parsed_value == 3.05 and st == "corrected"
    new2, _ = apply_event(obs(), ev(1, "struck", "2.98"))
    assert new2.struck and new2.parsed_value == 2.98


def test_withdraw_cannot_be_applied() -> None:
    with pytest.raises(ValueError, match="withdraw"):
        apply_event(obs(), ev(1, "withdraw"))


# --- resolve ------------------------------------------------------------------------


def test_statuses_without_events() -> None:
    store = store_of({**CONSISTENT, (P.FVC, R.Z): "x"})
    res = resolve_records(store, merge_events([]), default_settings())
    assert res.values[key()].status == "accepted_unflagged"
    assert res.values[key(P.FVC, R.Z)].status == "open_flag"
    assert res.values[key(P.FVC, R.Z)].open_severity == "error"
    assert all(f.change == "unchanged" for f in res.flags_resolved)
    assert {v.status for v in res.values.values()} <= set(STATUSES)


def test_correction_clears_a_flag_and_the_change_is_recorded() -> None:
    store = store_of({**CONSISTENT, (P.FVC, R.Z): "x"})
    res = resolve_records(
        store,
        merge_events([ev(1, "typed", "-0.9", k=key(P.FVC, R.Z))]),
        default_settings(),
    )
    v = res.values[key(P.FVC, R.Z)]
    assert (
        v.status == "corrected"
        and v.open_severity == ""
        and v.last_event_id == f"{1:032x}"
    )
    cleared = [f for f in res.flags_resolved if f.change == "cleared"]
    assert cleared and all(f.flag.rule_id == "ocr.not_a_number" for f in cleared)
    assert all(f.flag.record_id == "11" for f in cleared)
    assert any(f.rule_id == "ocr.not_a_number" for f in store.flags)  # raw untouched


def test_correction_can_raise_a_new_flag() -> None:
    store = store_of(CONSISTENT)
    res = resolve_records(
        store, merge_events([ev(1, "typed", "9.5")]), default_settings()
    )
    new = [f for f in res.flags_resolved if f.change == "new"]
    assert any(f.flag.rule_id.startswith("range.") for f in new)
    assert res.values[key()].status == "corrected"
    assert res.values[key()].open_severity in ("error", "check")


def test_disagreement_is_a_status_and_listed() -> None:
    store = store_of(CONSISTENT)
    res = resolve_records(
        store,
        merge_events([ev(1, "typed", "3.05"), ev(2, "typed", "3.50", reviewer="AB")]),
        default_settings(),
    )
    v = res.values[key()]
    assert v.status == "reviewer_disagreement" and v.resolved.parsed_value == 3.05
    assert not v.usable and v.reviewers == ("AB", "KH")
    assert key().to_string() in res.disagreements


def test_orphan_events_are_listed_never_dropped() -> None:
    store = store_of(CONSISTENT)
    gone = key(P.PEF)
    res = resolve_records(
        store, merge_events([ev(1, "typed", "5", k=gone)]), default_settings()
    )
    assert len(res.orphans) == 1 and res.orphans[0].key == gone.to_string()


def test_confirm_rules_fill_machine_confirmed_by() -> None:
    store = store_of({**CONSISTENT, **DEMO})
    results = {("11|pre", "FEV1"): GliRange(3.2, 3.2, 2.5, 2.7, -0.6, -0.4)}
    res = resolve_records(
        store, merge_events([]), default_settings(), gli_results=results
    )
    v = res.values[key(P.FEV1, R.Z)]
    assert "gli.z_agrees" in v.machine_confirmed_by
    assert v.status == "accepted_unflagged"  # machine evidence never sets the status


def test_resolved_row_round_trip_columns() -> None:
    store = store_of(CONSISTENT)
    res = resolve_records(store, merge_events([ev(1, "exclude")]), default_settings())
    row = res.values[key()].to_row()
    assert row["status"] == "excluded" and row["resolved_value"] == "3.05"
    assert set(row) == set(type(res.values[key()]).COLUMNS)


# --- answers on cells that carry a second reading, an OCR confidence or a marking -----


def test_struck_alone_on_a_cell_with_a_second_reading_or_ocr_confidence() -> None:
    """A manual value may not carry the second reading or the OCR confidence;
    before 8 Dec 2026 the bare ``struck`` kept both and the model refused it,
    after the event was already in the file."""
    from dataclasses import replace

    box = (0.5, 0.5, 0.55, 0.52)
    second = replace(obs(), bbox=box, second_reading_run=True, second_reading="3.05")
    new, st = apply_event(second, ev(1, "struck", ""))
    assert new.struck and new.parsed_value == 3.05 and st == "corrected"
    assert new.read_method is ReadMethod.MANUAL
    assert not new.second_reading_run and new.second_reading is None

    ocr = replace(obs(), read_method=ReadMethod.OCR, ocr_confidence=81.0)
    new, _ = apply_event(ocr, ev(1, "struck", ""))
    assert new.struck and new.parsed_value == 3.05 and new.ocr_confidence is None


def test_typed_value_keeps_the_reports_marking() -> None:
    """Red print cannot be typed: a typed number on a cell the image stage marked
    stays marked. An asterisk typed on an unmarked cell marks it."""
    from dataclasses import replace

    red = replace(obs(), marked=True)
    same, st = apply_event(red, ev(1, "typed", "3.05"))
    assert same.marked and st == "confirmed"
    other, st = apply_event(red, ev(1, "typed", "2.98"))
    assert other.marked and other.parsed_value == 2.98 and st == "corrected"
    struck, _ = apply_event(red, ev(1, "struck", "2.98"))
    assert struck.marked and struck.struck

    plain, _ = apply_event(obs(), ev(1, "typed", "2.98"))
    assert not plain.marked
    starred, _ = apply_event(obs(), ev(1, "typed", "2.98*"))
    assert starred.marked and starred.parsed_value == 2.98


# --- a reviewer's confirmation under an open error ---------------------------------

TRIALS = {
    **CONSISTENT,
    (P.FVC, R.TRIAL, 1): "2.69",  # Best, printed, but not among the trials printed
    (P.FVC, R.TRIAL, 2): "2.59",
    (P.FVC, R.TRIAL, 3): "2.61",
}
BEST = key(P.FVC, R.TRIAL, 1)


def test_an_open_error_blanks_a_value_nobody_has_answered() -> None:
    res = resolve_records(store_of(TRIALS), merge_events([]), default_settings())
    v = res.values[BEST]
    assert v.open_severity == "error" and v.status == "open_flag"
    assert not v.usable and not v.kept_on_confirmation


@pytest.mark.parametrize(
    ("action", "value", "status"),
    [("as_read", "", "confirmed"), ("typed", "2.69", "confirmed"), ("typed", "2.70", "corrected")],
)  # fmt: skip
def test_a_value_the_reviewer_confirmed_or_typed_is_used_under_an_open_error(
    action: str, value: str, status: str
) -> None:
    # the report can break a rule itself (a Best value that is not among the
    # trials it prints); a value checked against the page is what was printed
    events = [ev(1, action, value, k=BEST)]
    res = resolve_records(store_of(TRIALS), merge_events(events), default_settings())
    v = res.values[BEST]
    assert v.status == status and v.open_severity == "error"
    assert v.usable and v.kept_on_confirmation
    # the error itself is not settled: it stays open in the rerun's flags
    still = [
        r.flag.rule_id
        for r in res.flags_resolved
        if r.change != "cleared" and BEST in r.flag.keys
    ]
    assert "consistency.best_among_trials" in still


def test_exclusion_and_disagreement_still_blank_under_an_open_error() -> None:
    s = default_settings()
    excluded = resolve_records(
        store_of(TRIALS), merge_events([ev(1, "exclude", k=BEST)]), s
    ).values[BEST]
    assert excluded.status == "excluded" and not excluded.usable
    two = [ev(1, "as_read", k=BEST), ev(2, "typed", "2.60", reviewer="AB", k=BEST)]
    split = resolve_records(store_of(TRIALS), merge_events(two), s).values[BEST]
    assert split.status == "reviewer_disagreement" and not split.usable
    assert not excluded.kept_on_confirmation and not split.kept_on_confirmation


def test_confirming_what_cannot_be_read_does_not_make_it_a_value() -> None:
    spec = {**CONSISTENT, (P.FVC, R.Z): "x"}
    events = [ev(1, "as_read", k=key(P.FVC, R.Z))]
    res = resolve_records(store_of(spec), merge_events(events), default_settings())
    v = res.values[key(P.FVC, R.Z)]
    assert v.status == "confirmed" and v.open_severity == "error"
    assert not v.usable and not v.kept_on_confirmation


# --- rules that could not be rerun, and answers on another reading ------------------


def test_gli_flags_stand_when_the_gli_rules_cannot_be_rerun() -> None:
    """Without R at export the gli rules do not run, and every gli flag of the raw
    run was written as cleared: the values read as accepted."""
    from spirotrace.checks import check_records

    store = store_of({**CONSISTENT, **DEMO})
    far = {("11|pre", "FEV1"): GliRange(4.2, 4.2, 3.5, 3.7, 2.4, 2.6)}
    with_r = check_records(store.records, default_settings(), gli_results=far)
    store.flags = list(with_r.flags)
    gli = [f for f in store.flags if f.layer == "gli" and f.severity.value != "confirm"]
    assert gli, "the test needs an open gli flag in the raw run"
    res = resolve_records(store, merge_events([]), default_settings())  # no R
    assert res.check.rules_not_run
    kept = [r for r in res.flags_resolved if r.flag.layer == "gli"]
    assert {r.change for r in kept} == {"not_rerun"}
    assert not [r for r in res.flags_resolved if r.change == "cleared"]
    flagged = gli[0].keys[0]
    assert res.values[flagged].status == "open_flag"
    assert gli[0].flag_key in {f.flag_key for f in res.open_flags("11")}
    # with R the same resolve reruns them: nothing is carried
    again = resolve_records(
        store, merge_events([]), default_settings(), gli_results=far
    )
    assert "not_rerun" not in {r.change for r in again.flags_resolved}


def seen(seq: int, action: str, before: str, value: str = "") -> Event:
    e = ev(seq, action, value)
    return Event(
        e.event_id,
        e.sequence,
        e.time,
        e.reviewer,
        e.record_id,
        e.key,
        e.action,
        e.value,
        before_raw=before,
        note=e.note,
    )


def resolved_live(store, events):
    live, stale = live_events(events, store)
    res = resolve_records(store, merge_events(live), default_settings())
    res.stale = stale
    return res


@pytest.mark.parametrize("action", ["as_read", "exclude", "struck"])
def test_an_answer_that_rested_on_another_reading_is_set_aside(action: str) -> None:
    """The reviewer confirmed 3.05; a later run reads 3.50 in the same place. The
    confirmation was applied to the new number with nothing said."""
    store = store_of({**CONSISTENT, (P.FEV1, R.PRE): "3.50"})
    res = resolved_live(store, [seen(1, action, "3.05")])
    v = res.values[key()]
    assert v.status in ("accepted_unflagged", "open_flag") and v.last_event_id == ""
    assert v.resolved.raw_text == "3.50" and not v.resolved.struck
    assert [e.event_id for e in res.stale] == [f"{1:032x}"]
    # the same answer on the reading it was given for is applied
    same = resolved_live(store, [seen(1, action, "3.50")])
    assert same.stale == [] and same.values[key()].last_event_id == f"{1:032x}"


def test_a_typed_value_does_not_depend_on_what_was_read() -> None:
    store = store_of({**CONSISTENT, (P.FEV1, R.PRE): "3.50"})
    res = resolved_live(store, [seen(1, "typed", "3.05", "3.05")])
    assert res.stale == [] and res.values[key()].status == "corrected"
    struck = resolved_live(store, [seen(1, "struck", "3.05", "3.05")])
    assert struck.stale == [] and struck.values[key()].resolved.struck


def test_an_answer_with_no_recorded_text_or_no_key_is_never_set_aside() -> None:
    store = store_of(CONSISTENT)
    gone = key(P.PEF)
    orphan = Event(
        f"{2:032x}",
        2,
        "2026-11-02T10:02:00+13:00",
        "KH",
        "11",
        gone.to_string(),
        "as_read",
        "",
        before_raw="9.9",
    )
    live, stale = live_events([ev(1, "as_read"), orphan], store)
    assert len(live) == 2 and stale == []


def test_of_record_and_open_flags_give_each_record_its_own() -> None:
    a = cells({**CONSISTENT, (P.FVC, R.Z): "x"}, "11")
    b = cells(CONSISTENT, "12")
    store = RawStore(
        records=[
            ReadRecord(r.record, dict(r.observations), list(r.conditions))
            for r in (a, b)
        ],
        flags=run(a, b),
    )
    res = resolve_records(store, merge_events([]), default_settings())
    for rid in ("11", "12"):
        want = {k for k, v in res.values.items() if v.observation.record_id == rid}
        assert set(res.of_record(rid)) == want and want
    assert res.of_record("11") is not res.of_record("11")  # the caller's own dict
    assert res.of_record("nobody") == {}
    assert {f.record_id for f in res.open_flags("11")} == {"11"}
    assert res.open_flags("12") == [] and res.open_flags("nobody") == []


def test_of_record_gives_a_value_replaced_after_the_first_call() -> None:
    from dataclasses import replace

    store = store_of(CONSISTENT)
    res = resolve_records(store, merge_events([]), default_settings())
    before = res.of_record("11")[key()]
    res.values[key()] = replace(before, status="confirmed")
    assert res.of_record("11")[key()].status == "confirmed"
