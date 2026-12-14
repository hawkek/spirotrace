"""review: the keyboard answers, the queue, the service and the local server.

Synthetic records from checks_helpers; the server tests run the pipeline on
the fake reader's two tiny PDFs in tmp_path and talk to a real
ThreadingHTTPServer on a free port of 127.0.0.1.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from checks_helpers import HASH, P, R, cells, run
from test_pipeline import fake_reader, project

from spirotrace import cli
from spirotrace.checks import Flag, Severity
from spirotrace.config import default_settings, load_settings
from spirotrace.layouts import conditions as cond
from spirotrace.model import ObservationKey
from spirotrace.pipeline import run_project
from spirotrace.resolve import merge_events
from spirotrace.review import (
    AnswerError,
    ReviewError,
    ReviewServer,
    ReviewService,
    build_queue,
    is_gli_input,
    parse_answer,
    raw_open_flags,
    record_sort_key,
)
from spirotrace.review import server as review_server
from spirotrace.rspiro import RspiroError
from spirotrace.store import Event, RawStore, ReadRecord, read_events, read_sessions

LAYOUT = "layout_x"


def key(p=P.FEV1, r=R.PRE, pos=1, page=1) -> ObservationKey:
    return ObservationKey(HASH, page, LAYOUT, p, r, pos)


# --- answers --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "action", "value"),
    [
        ("=", "as_read", ""),
        (" NA ", "not_readable", ""),
        ("empty", "empty", ""),
        ("-", "dash", ""),
        ("struck", "struck", ""),
        ("struck 2.98", "struck", "2.98"),
        ("3.05", "typed", "3.05"),
        ("3,05", "typed", "3,05"),
    ],
)
def test_keyboard_answers_map_to_actions(text: str, action: str, value: str) -> None:
    a = parse_answer(text, key(), has_own_answer=False)
    assert (a.action, a.value, a.note) == (action, value, "")


def test_exclude_needs_a_note_and_withdraw_needs_an_own_answer() -> None:
    a = parse_answer("x  pre and post swapped", key(), has_own_answer=False)
    assert (a.action, a.note) == ("exclude", "pre and post swapped")
    with pytest.raises(AnswerError, match="note"):
        parse_answer("x", key(), has_own_answer=False)
    with pytest.raises(AnswerError, match="withdraw"):
        parse_answer("withdraw", key(), has_own_answer=False)
    assert parse_answer("withdraw", key(), has_own_answer=True).action == "withdraw"
    with pytest.raises(AnswerError, match="type an answer"):
        parse_answer("   ", key(), has_own_answer=False)


def test_typed_values_are_validated_by_kind() -> None:
    with pytest.raises(AnswerError, match="not a number"):
        parse_answer("abc", key(), has_own_answer=False)
    with pytest.raises(AnswerError, match="not a number"):
        parse_answer("struck abc", key(), has_own_answer=False)
    # a ratio in its printed form, a date day first, a category as typed
    assert parse_answer("82", key(P.FEV1_FVC), has_own_answer=False).value == "82"
    date_key = key(P.TEST_DATE, R.MEASURED)
    assert parse_answer("03/11/2026", date_key, has_own_answer=False).action == "typed"
    with pytest.raises(AnswerError, match="date"):
        parse_answer("yesterday", date_key, has_own_answer=False)
    assert parse_answer("Female", key(P.SEX, R.MEASURED), has_own_answer=False).value


# --- the queue ------------------------------------------------------------------------


def ev(seq: int, action: str, value: str = "", reviewer: str = "KH", k=None) -> Event:
    return Event(
        f"{seq:032x}",
        seq,
        f"2026-11-02T10:{seq:02d}:00+13:00",
        reviewer,
        "11",
        (k or key()).to_string(),
        action,
        value,
        note="not this test" if action == "exclude" else "",
    )


SPEC = {
    (P.FEV1, R.PRE): "3.05",
    (P.FVC, R.PRE): "3.70",
    (P.FEV1_FVC, R.PRE): "0.824",
    (P.FEV1, R.Z): "-0.50",
    (P.FVC, R.Z): "x",  # ocr error
    (P.PEF, R.PRE): "15.0",  # outside the typical range, inside the possible: a check
}


def store_of(spec=SPEC, record_id: str = "11") -> RawStore:
    rec = cells(spec, record_id)
    return RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        flags=run(rec),
        file_names={HASH: f"{record_id}.pdf"},
    )


def test_queue_has_one_item_per_flagged_cell_errors_first() -> None:
    store = store_of()
    q = build_queue(store, raw_open_flags(store), merge_events([]), "KH")
    cells_in_queue = [(it.key.parameter, it.key.column_role, it.severity) for it in q]
    assert (P.FVC, R.Z, "error") == cells_in_queue[0]
    assert all(sev == "check" for _, _, sev in cells_in_queue[1:])
    assert len({it.key for it in q}) == len(q)
    severities = {f["severity"] for it in q for f in it.flags}
    assert severities <= {"error", "check"}  # notes and confirms are never queued
    first = q[0]
    assert first.raw_text == "x" and first.value_state == "unreadable"
    assert {c["role"] for c in first.row} == {"pre"}  # the same row's other cells
    j = first.to_json()
    assert j["key"] == first.key.to_string() and j["has_image"] and not j["answered"]


def test_core_fields_come_first_and_core_only_filters() -> None:
    store = store_of()
    core = ((P.PEF, R.PRE),)
    q = build_queue(store, raw_open_flags(store), merge_events([]), "KH", core)
    assert q[0].core and (q[0].key.parameter, q[0].key.column_role) == core[0]
    assert not q[1].core and q[1].severity == "error"
    only = build_queue(
        store, raw_open_flags(store), merge_events([]), "KH", core, core_only=True
    )
    assert [(it.key.parameter, it.key.column_role) for it in only] == [core[0]]


def test_own_answers_mark_the_item_and_others_are_shown() -> None:
    store = store_of()
    bad = key(P.FVC, R.Z)
    merged = merge_events(
        [ev(1, "typed", "-0.3", k=bad), ev(2, "as_read", reviewer="AB", k=bad)]
    )
    q = build_queue(store, raw_open_flags(store), merged, "KH")
    item = next(it for it in q if it.key == bad)
    assert item.answered and item.mine == {
        "reviewer": "KH",
        "action": "typed",
        "value": "-0.3",
        "note": "",
    }
    assert item.others == [
        {"reviewer": "AB", "action": "as_read", "value": "", "note": ""}
    ]
    other = next(it for it in q if it.key != bad)
    assert not other.answered and other.mine is None


def test_an_item_says_whether_a_rule_still_fires_on_it() -> None:
    store = store_of()
    bad = key(P.FVC, R.Z)
    merged = merge_events([ev(1, "as_read", k=bad)])
    # the answer did not settle the error: the rerun still names the cell
    still = build_queue(store, raw_open_flags(store), merged, "KH")
    item = next(it for it in still if it.key == bad)
    assert item.answered and item.open_severity == "error"
    assert item.to_json()["open_severity"] == "error"
    assert {it.open_severity for it in still if it.key != bad} == {"check"}
    # the answer settled it: the item is kept for the reviewer, with the raw
    # run's flags to read, but nothing is open on it
    settled = build_queue(store, {}, merged, "KH")
    assert [it.key for it in settled] == [bad]
    assert settled[0].flags and settled[0].open_severity == ""


def test_a_trial_item_shows_every_trial_of_its_printed_row() -> None:
    # "best not among the trials" names only the Best cell, and the misread value
    # is usually one of the trials: they are the same printed row (one parameter,
    # the Best column and the trial columns), so the item must show them all
    spec = {
        **SPEC,
        (P.FVC, R.TRIAL, 1): "2.69",
        (P.FVC, R.TRIAL, 2): "2.59",
        (P.FVC, R.TRIAL, 3): "2.61",
        (P.FVC, R.TRIAL, 4): "2.50",
        (P.FEV1, R.TRIAL, 2): "2.10",
    }
    store = store_of(spec)
    q = build_queue(store, raw_open_flags(store), merge_events([]), "KH")
    best = next(it for it in q if it.key == key(P.FVC, R.TRIAL, 1))
    assert "consistency.best_among_trials" in [f["rule_id"] for f in best.flags]
    row = best.to_json()["row"]
    assert [(c["role"], c["position"], c["raw"]) for c in row] == [
        ("trial", "2", "2.59"),
        ("trial", "3", "2.61"),
        ("trial", "4", "2.50"),
    ]
    assert row[0]["key"] == key(P.FVC, R.TRIAL, 2).to_string()
    # none of the trials is flagged, yet each can be opened from the row
    assert key(P.FVC, R.TRIAL, 3) not in {it.key for it in q}
    opened = build_queue(
        store,
        raw_open_flags(store),
        merge_events([]),
        "KH",
        also=[key(P.FVC, R.TRIAL, 3)],
    )
    third = next(it for it in opened if it.key == key(P.FVC, R.TRIAL, 3))
    assert [c["position"] for c in third.row] == ["1", "2", "4"]
    # a summary cell keeps its own row: the other columns at its position only
    z = next(it for it in q if it.key == key(P.FVC, R.Z))
    assert {(c["role"], c["position"]) for c in z.row} == {
        ("pre", "1"),
        ("trial", "1"),
    }


def test_record_level_flags_are_notes_on_the_items() -> None:
    rec = cells(SPEC)
    rec.note(cond.PARSER_CRASHED, "tables")
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        flags=run(rec),
    )
    q = build_queue(store, raw_open_flags(store), merge_events([]), "KH")
    assert any(f.record_level for f in store.flags)
    assert q and all(
        any(n.startswith("input.stage_failed") for n in it.record_notes) for it in q
    )


def test_record_order_and_gli_inputs() -> None:
    ids = ["12", "9", "100-2", "100", "9A", "f0a1b2c3d4"]
    assert sorted(ids, key=record_sort_key) == [
        "9",
        "9A",
        "12",
        "100",
        "100-2",
        "f0a1b2c3d4",
    ]
    assert is_gli_input(key(P.FEV1, R.PRE))
    assert is_gli_input(key(P.DLCO, R.MEASURED))
    assert is_gli_input(key(P.AGE, R.MEASURED))
    assert is_gli_input(key(P.FVC, R.POST_Z))
    assert not is_gli_input(key(P.FEV1, R.TRIAL, 2))
    assert not is_gli_input(key(P.PEF, R.PRE))
    assert not is_gli_input(key(P.TLC, R.MEASURED))


# --- the service ------------------------------------------------------------------------


def ran_project(tmp_path: Path) -> tuple[Path, RawStore]:
    from spirotrace.store import read_raw

    folder = project(tmp_path)
    run_project(folder, load_settings(folder), fake_reader)
    return folder, read_raw(folder / "outputs" / "raw")


def test_answer_appends_an_event_and_reruns_the_record(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    q = svc.queue()
    assert [it.record_id for it in q] == ["11", "12"]
    assert svc.counts()["open"] == 2
    it = q[0]
    out = svc.answer(
        {
            "record_id": it.record_id,
            "key": it.key_string,
            "answer": "-0.3",
            "shown_at": "2026-11-02T10:00:00+13:00",
            "elapsed_ms": 4200,
        }
    )
    assert out["ok"] and out["action"] == "typed" and out["open"] == 1
    events = read_events(folder / "review")
    assert len(events) == 1
    e = events[0]
    assert (e.action, e.value, e.before_raw, e.reviewer) == ("typed", "-0.3", "x", "KH")
    assert e.open_rules == "ocr.not_a_number" and e.elapsed_ms == 4200
    assert e.shown_at == "2026-11-02T10:00:00+13:00" and e.source == "app"
    assert e.template_id == it.key.template_id
    # the record's error cleared: the item left the queue, record 12 is still there
    assert [i.record_id for i in svc.queue() if not i.answered] == ["12"]
    assert svc.items(show_answered=True)[0]["record_id"] == "11"
    # a bad answer is refused and writes nothing
    with pytest.raises(AnswerError):
        svc.answer({"record_id": "12", "key": q[1].key_string, "answer": "abc"})
    with pytest.raises(ReviewError, match="unknown"):
        svc.answer({"record_id": "99", "key": q[1].key_string, "answer": "="})
    assert len(read_events(folder / "review")) == 1
    closed = svc.close()
    rows = read_sessions(folder / "review")
    assert closed["answers"] == 1 and rows[0]["answers"] == "1"
    assert rows[0]["started"] <= rows[0]["ended"]
    assert svc.close()["answers"] == 1 and len(read_sessions(folder / "review")) == 1


def test_service_starts_from_the_rerun_when_events_exist(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    it = svc.queue()[0]
    svc.answer({"record_id": it.record_id, "key": it.key_string, "answer": "-0.3"})
    again = ReviewService(folder, load_settings(folder), store, "AB")
    # the other reviewer sees record 11's error gone and 12's still open
    assert [i.record_id for i in again.queue()] == ["12"]
    assert again.counts()["answers"] == 0


class FailingBridge:
    """Rscript is configured but the run fails (a timeout, a crash)."""

    def __init__(self) -> None:
        self.calls = 0

    def compute(self, subjects):
        self.calls += 1
        raise RspiroError("Rscript exit 1: simulated")


def gli_project(
    tmp_path: Path,
) -> tuple[Path, RawStore, ObservationKey, ObservationKey]:
    """A record whose raw run left a gli error on its z cell; (.., FEV1 key, z key)."""
    rec = cells(
        {
            (P.SEX, R.MEASURED): "Female",
            (P.AGE, R.MEASURED): "24",
            (P.HEIGHT, R.MEASURED): "172.5",
            (P.REFERENCE_SPIROMETRY, R.MEASURED): "GLI 2012 Caucasian",
            (P.FEV1, R.PRE): "3.85",
            (P.FVC, R.PRE): "4.50",
            (P.FEV1, R.Z): "-3.90",
        }
    )
    z = ObservationKey(HASH, 1, LAYOUT, P.FEV1, R.Z, 1)
    gli = Flag("gli.z_disagrees", "gli", Severity.ERROR, "11", (z,), 1, "synthetic")
    store = RawStore(
        records=[ReadRecord(rec.record, dict(rec.observations), list(rec.conditions))],
        flags=[*run(rec), gli],
        file_names={HASH: "11.pdf"},
    )
    (tmp_path / "review").mkdir()
    return tmp_path, store, key(P.FEV1, R.PRE), z


def test_gli_flags_are_kept_when_r_is_configured_but_fails(tmp_path: Path) -> None:
    # a failed R run says nothing about the values: its flags must not read as cleared
    folder, store, fev1, z = gli_project(tmp_path)
    bridge = FailingBridge()
    svc = ReviewService(folder, default_settings(), store, "KH", bridge=bridge)

    def z_open(s: ReviewService) -> bool:
        return any(it.key == z and it.open_severity == "error" for it in s.queue())

    assert z_open(svc)
    svc.answer({"record_id": "11", "key": fev1.to_string(), "answer": "="})
    assert bridge.calls == 1 and z_open(svc)
    # and at the next start, where every record is rerun
    notices: list[str] = []
    again = ReviewService(
        folder, default_settings(), store, "KH", bridge=bridge, notice=notices.append
    )
    assert bridge.calls == 2 and z_open(again)
    assert any("rspiro did not run" in n for n in notices)
    # as when no R is configured at all
    assert z_open(ReviewService(folder, default_settings(), store, "KH"))


def test_the_session_starts_once_the_queue_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the rerun at start can take minutes in R: waiting for it is not review time
    folder, store, fev1, _z = gli_project(tmp_path)
    first = ReviewService(folder, default_settings(), store, "KH")
    first.answer({"record_id": "11", "key": fev1.to_string(), "answer": "="})
    clock = iter(f"2026-12-14T10:00:{s:02d}+13:00" for s in range(60))
    monkeypatch.setattr(review_server, "now_iso", lambda: next(clock))
    seen: list[str] = []

    class SlowBridge:
        def compute(self, subjects):
            seen.append(review_server.now_iso())
            return {}

    notices: list[str] = []
    svc = ReviewService(
        folder,
        default_settings(),
        store,
        "KH",
        bridge=SlowBridge(),
        notice=notices.append,
    )
    assert seen and svc.started > seen[-1]
    # the wait is announced before it starts, in counts only
    assert notices and "1 answer" in notices[0]


def test_withdraw_reopens_the_item(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    it = svc.queue()[0]
    svc.answer({"record_id": it.record_id, "key": it.key_string, "answer": "-0.3"})
    assert svc.counts()["open"] == 1
    svc.answer({"record_id": it.record_id, "key": it.key_string, "answer": "withdraw"})
    assert svc.counts()["open"] == 2
    assert [e.action for e in read_events(folder / "review")] == ["typed", "withdraw"]


def test_values_still_an_error_after_an_answer_are_their_own_list(
    tmp_path: Path,
) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    first, second = svc.queue()
    assert svc.counts()["still_error"] == 2
    # confirming an unreadable cell as read leaves its error open: answered, so
    # hidden from the queue, yet still blank in the dataset
    svc.answer({"record_id": "12", "key": second.key_string, "answer": "="})
    assert svc.counts()["open"] == 1 and svc.counts()["still_error"] == 2
    listed = svc.items(still_error=True)
    assert [(i["record_id"], i["answered"]) for i in listed] == [
        ("11", False),
        ("12", True),
    ]
    # a value that settles the error takes the cell off the list
    svc.answer({"record_id": "11", "key": first.key_string, "answer": "-0.3"})
    assert [i["record_id"] for i in svc.items(still_error=True)] == ["12"]
    assert svc.counts()["still_error"] == 1
    svc.answer({"record_id": "12", "key": second.key_string, "answer": "-0.4"})
    assert svc.items(still_error=True) == [] and svc.counts()["still_error"] == 0


def test_an_unflagged_cell_on_the_row_can_be_opened_and_corrected(
    tmp_path: Path,
) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    flagged = svc.queue()[0]
    # the row context names each neighbour's key so the page can open it
    neighbour = flagged.to_json()["row"][0]
    assert neighbour["key"] != flagged.key_string
    assert neighbour["key"] not in {it.key_string for it in svc.queue()}
    opened = svc.item(flagged.record_id, neighbour["key"])
    assert opened["key"] == neighbour["key"] and opened["flags"] == []
    assert opened["open_severity"] == "" and not opened["answered"]
    assert any(c["key"] == flagged.key_string for c in opened["row"])
    with pytest.raises(ReviewError, match="unknown"):
        svc.item("99", neighbour["key"])
    # opening it adds nothing to the queue; correcting it does, as an answered item
    assert len(svc.queue()) == 2
    out = svc.answer(
        {"record_id": flagged.record_id, "key": neighbour["key"], "answer": "3.71"}
    )
    assert out["ok"] and out["action"] == "typed"
    answered = [it for it in svc.queue() if it.answered]
    assert [it.key_string for it in answered] == [neighbour["key"]]
    # no rule of the flag queue names it; the post-derive check that the
    # pattern cannot be computed does, and the event records what was open
    assert read_events(folder / "review")[0].open_rules == (
        "derived.pattern_not_computed"
    )
    # the row now shows the correction beside what was read
    row = svc.item(flagged.record_id, flagged.key_string)["row"]
    assert [c["answer"] for c in row if c["key"] == neighbour["key"]] == ["3.71"]


def test_snippet_and_page_are_png_with_the_cell_boxed(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    it = svc.queue()[0]
    snippet = svc.snippet_png(it.record_id, it.key_string)
    page = svc.page_png(it.record_id, it.key_string)
    assert snippet[:4] == b"\x89PNG" and page[:4] == b"\x89PNG"
    assert len(page) > len(snippet)
    # the page is rendered once and kept for the next cell of the same page
    svc.snippet_png(it.record_id, it.key_string)
    assert len(svc._pages) == 1
    with pytest.raises(ReviewError):
        svc.snippet_png(it.record_id, "not:a:key")
    other = svc.queue()[1]
    (folder / "reports" / store.file_names[other.key.file_hash]).unlink()
    with pytest.raises(ReviewError, match="reports/"):
        svc.snippet_png(other.record_id, other.key_string)


# --- the server -------------------------------------------------------------------------


class Client:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    def get(self, path: str, host: str | None = None):
        req = urllib.request.Request(self.url + path)
        if host:
            req.add_header("Host", host)
        return urllib.request.urlopen(req, timeout=10)

    def json(self, path: str) -> dict:
        with self.get(path) as r:
            return json.loads(r.read().decode("utf-8"))

    def post(self, path: str, payload: dict | None = None) -> tuple[int, dict]:
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            self.url + path,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))


@pytest.fixture
def served(tmp_path: Path):
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    server = ReviewServer(svc, 0)
    done: dict = {}

    def run_server() -> None:
        done.update(server.serve(open_browser=False))

    t = threading.Thread(target=run_server, daemon=True)
    t.start()
    yield folder, svc, server, Client(server.url), done, t
    if t.is_alive():
        server.stop()
        t.join(5)


def test_server_serves_page_items_images_and_answers(served) -> None:
    folder, _svc, _server, c, done, t = served
    with c.get("/") as r:
        html = r.read().decode("utf-8")
    assert "spirotrace review" in html and "/answers" in html and "/issues" in html
    # the flag queue of the earlier page is still served
    with c.get("/classic") as r:
        classic = r.read().decode("utf-8")
    assert "/answer" in classic
    assert 'id="stillError"' in classic and "/items?still=1" in classic
    items = c.json("/items")["items"]
    assert len(items) == 2 and items[0]["record_id"] == "11"
    status = c.json("/status")
    assert status["reviewer"] == "KH" and status["open"] == 2
    assert status["still_error"] == 2 and len(c.json("/items?still=1")["items"]) == 2
    beside = items[0]["row"][0]["key"]
    one = c.json(f"/item?record={items[0]['record_id']}&key={beside}")["item"]
    assert one["key"] == beside and one["flags"] == []
    with c.get(f"/snippet?record={items[0]['record_id']}&key={items[0]['key']}") as r:
        assert r.headers["Content-Type"] == "image/png" and r.read()[:4] == b"\x89PNG"
    with c.get(f"/page?record={items[0]['record_id']}&key={items[0]['key']}") as r:
        assert r.read()[:4] == b"\x89PNG"
    code, out = c.post(
        "/answer",
        {
            "record_id": items[0]["record_id"],
            "key": items[0]["key"],
            "answer": "-0.3",
            "shown_at": "2026-11-02T10:00:00+13:00",
            "elapsed_ms": 1500,
        },
    )
    assert code == 200 and out["ok"] and out["open"] == 1
    assert len(c.json("/items")["items"]) == 1
    assert len(c.json("/items?answered=1")["items"]) == 2
    assert [i["record_id"] for i in c.json("/items?still=1")["items"]] == ["12"]
    code, out = c.post(
        "/answer", {"record_id": "12", "key": items[1]["key"], "answer": "abc"}
    )
    assert code == 400 and "not a number" in out["error"]
    code, out = c.post("/answer", {"record_id": "12", "key": "bad", "answer": "="})
    assert code == 400 and "key" in out["error"]
    code, out = c.post("/nothing")
    assert code == 404
    with pytest.raises(urllib.error.HTTPError) as exc:
        c.get("/nothing")
    assert exc.value.code == 404
    # requests from another host name are refused
    with pytest.raises(urllib.error.HTTPError) as exc:
        c.get("/items", host="evil.example")
    assert exc.value.code == 403
    code, out = c.post("/quit")
    assert code == 200 and out["ok"]
    t.join(10)
    assert not t.is_alive() and done["answers"] == 1
    assert read_sessions(folder / "review")[0]["answers"] == "1"
    assert len(read_events(folder / "review")) == 1


def test_cli_review_runs_headless_and_refuses_without_a_store(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    folder = tmp_path / "empty"
    assert cli.main(["init", str(folder)]) == 0
    assert cli.main(["review", "--project", str(folder), "--reviewer", "KH"]) == 2
    assert "run `spirotrace run` first" in capsys.readouterr().out

    folder, _store = ran_project(tmp_path / "study")
    assert cli.main(["review", "--project", str(folder), "--reviewer", "k h"]) == 2
    assert (
        cli.main(
            ["review", "--project", str(folder), "--reviewer", "KH", "--core-only"]
        )
        == 2
    )
    assert "CORE_FIELDS" in capsys.readouterr().out

    # a headless session: the server is stopped from another thread once it is up
    from spirotrace.review import server as server_mod

    started: dict = {}
    real_serve = server_mod.ReviewServer.serve

    def serve_and_stop(self, *, open_browser=True):
        started["url"] = self.url
        threading.Timer(0.3, self.stop).start()
        return real_serve(self, open_browser=open_browser)

    monkeypatch.setattr(server_mod.ReviewServer, "serve", serve_and_stop)
    assert (
        cli.main(
            ["review", "--project", str(folder), "--reviewer", "KH", "--no-browser"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert (
        "worklist: " in out
        and "open for this reviewer" in out
        and started["url"].startswith("http://127.0.0.1:")
    )
    assert "session ended: 0 answers" in out
    # no record id on the console; the address carries a random port, so it goes first
    assert "11" not in out.replace(started["url"], "").replace("spirotrace 0", "")
    assert len(read_sessions(folder / "review")) == 1


def test_an_answer_that_cannot_be_applied_is_refused_before_it_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The events file is append-only: an answer the model refuses must never
    reach it, or every later export fails on that row."""
    from spirotrace.model import ModelError
    from spirotrace.review import server as server_mod

    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    it = svc.queue()[0]

    def refuse(obs, event):
        raise ModelError("not allowed on a manual value")

    monkeypatch.setattr(server_mod, "apply_event", refuse)
    with pytest.raises(ReviewError, match="cannot be applied"):
        svc.answer({"record_id": it.record_id, "key": it.key_string, "answer": "2.5"})
    assert read_events(folder / "review") == [] and svc.answers == 0
    assert svc.counts()["open"] == 2


def test_reviewer_initials_keep_the_case_they_were_first_written_in(
    tmp_path: Path,
) -> None:
    """Windows file names ignore case: ``kh`` would append to ``events_KH.csv``
    and the next read would refuse the file as holding another reviewer's rows."""
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    it = svc.queue()[0]
    svc.answer({"record_id": it.record_id, "key": it.key_string, "answer": "-0.3"})
    svc.close()

    again = ReviewService(folder, load_settings(folder), store, "kh")
    assert again.reviewer == "KH"
    it2 = next(i for i in again.queue() if not i.answered)
    again.answer({"record_id": it2.record_id, "key": it2.key_string, "answer": "na"})
    again.close()
    events = read_events(folder / "review")
    assert [e.reviewer for e in events] == ["KH", "KH"]
    assert sorted(p.name for p in (folder / "review").iterdir()) == [
        "events_KH.csv",
        "sessions_KH.csv",
    ]
    assert {r["reviewer"] for r in read_sessions(folder / "review")} == {"KH"}


# --- the page view ----------------------------------------------------------------------


def test_page_view_shows_every_value_of_a_page_and_how_it_got_there(
    tmp_path: Path,
) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    assert [(r["record_id"], r["pages"]) for r in svc.records()] == [
        ("11", [1]),
        ("12", [1]),
    ]
    first, second = svc.queue()
    view = svc.page_view("11", 1)
    rec = store.by_id()["11"]
    assert view["record_id"] == "11" and view["page"] == 1 and view["pages"] == [1]
    # one entry per value read from the page, placed or not
    shown = view["boxes"] + view["unplaced"]
    assert {b["key"] for b in shown} == {k.to_string() for k in rec.observations}
    for b in view["boxes"]:
        x0, y0, x1, y1 = b["box"]
        assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1
    by_key = {b["key"]: b for b in shown}
    flagged = by_key[first.key_string]
    assert flagged["outcome"] == "error" and flagged["label"] == "blank: open error"
    assert flagged["dataset"] == "" and flagged["raw"] == "x"
    assert [f["rule_id"] for f in flagged["flags"]] == ["ocr.not_a_number"]
    plain = next(b for b in shown if b["name"] == "FEV1 · pre")
    assert plain["outcome"] == "read" and plain["label"] == "read, no flag"
    assert plain["dataset"] == "3.05" and plain["flags"] == []
    ratio = next(b for b in shown if b["name"] == "FEV1_FVC · pre")
    assert ratio["raw"] == "0.824" and ratio["dataset"] == "0.824"
    # the dataset's own form of a number, not the page's: "3.70" is stored as 3.7
    fvc = next(b for b in shown if b["name"] == "FVC · pre")
    assert fvc["raw"] == "3.70" and fvc["dataset"] == "3.7"
    assert (
        view["counts"]["read, no flag"] >= 2
        and view["counts"]["blank: open error"] == 1
    )
    # looking writes nothing
    assert read_events(folder / "review") == [] and svc.counts()["answers"] == 0
    with pytest.raises(ReviewError, match="unknown record"):
        svc.page_view("99", 1)
    with pytest.raises(ReviewError, match="no page 7"):
        svc.page_view("11", 7)

    # an answer shows at once: corrected, and in the dataset
    svc.answer({"record_id": "11", "key": first.key_string, "answer": "-0.3"})
    after = {b["key"]: b for b in svc.page_view("11", 1)["boxes"]}[first.key_string]
    assert after["outcome"] == "corrected" and after["dataset"] == "-0.3"
    assert after["answer"] == "typed -0.3" and after["flags"] == []
    # confirming an unreadable cell as read leaves its error open
    svc.answer({"record_id": "12", "key": second.key_string, "answer": "="})
    kept = {b["key"]: b for b in svc.page_view("12", 1)["boxes"]}[second.key_string]
    assert kept["answer"] == "as_read" and kept["flags"] and kept["dataset"] == ""
    assert kept["label"].startswith("blank")


def test_page_image_is_the_whole_page_without_a_box(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    png = svc.page_image_png("11", 1)
    assert png[:4] == b"\x89PNG" and len(svc._pages) == 1
    with pytest.raises(ReviewError, match="no page 3"):
        svc.page_image_png("11", 3)


def test_server_serves_the_page_view(served) -> None:
    _folder, _svc, _server, c, _done, _t = served
    with c.get("/view") as r:
        html = r.read().decode("utf-8")
    assert "spirotrace page view" in html and "/pageview" in html
    records = c.json("/records")["records"]
    assert [r["record_id"] for r in records] == ["11", "12"]
    view = c.json("/pageview?record=11&page=1")
    assert view["record_id"] == "11" and len(view["boxes"]) >= 3
    with c.get("/pageimage?record=11&page=1") as r:
        assert r.headers["Content-Type"] == "image/png" and r.read()[:4] == b"\x89PNG"
    for bad in ("/pageview?record=99&page=1", "/pageview?record=11&page=x"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            c.get(bad)
        assert exc.value.code == 400
    # the review page links to the view and opens a value the view sends it
    with c.get("/") as r:
        review = r.read().decode("utf-8")
    assert 'id="pageView"' in review and "/view?record=" in review
    assert 'params.get("key")' in review


def test_a_small_box_inside_a_large_one_stays_on_top(served) -> None:
    from spirotrace.review.pageview import stack_layers

    # a free-text block printed over a whole table, one row of it, one cell
    block = [0.05, 0.60, 0.95, 0.90]
    row = [0.05, 0.70, 0.95, 0.72]
    cell = [0.30, 0.70, 0.36, 0.72]
    assert stack_layers([block, cell, row]) == [1, 3, 2]
    # boxes of one size keep their order, so no two share a layer
    assert stack_layers([cell, cell, block]) == [2, 3, 1]
    _folder, svc, _server, c, _done, _t = served
    boxes = svc.page_view("11", 1)["boxes"]
    assert sorted(b["layer"] for b in boxes) == list(range(1, len(boxes) + 1))
    with c.get("/view") as r:
        html = r.read().decode("utf-8")
    # the screen stacks by that layer, and pointing at a box never lifts it
    # over the smaller boxes inside it
    assert "zIndex = b.layer" in html
    assert ".cell:hover" in html and "z-index: 3" not in html
    # values that share one spot (two fields read from one line) are listed on a click
    assert "function valuesAt" in html and "values recorded at this spot" in html


# --- browsing one value across every record ---------------------------------------------


def test_browse_lists_one_value_of_every_record_flagged_or_not(tmp_path: Path) -> None:
    folder, store = ran_project(tmp_path)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    flagged = svc.queue()[0]
    neighbour = ObservationKey.from_string(flagged.to_json()["row"][0]["key"])
    # every value the records hold can be chosen, with how many records have it
    on_offer = {(v["parameter"], v["role"]): v["n"] for v in svc.values()}
    assert on_offer[(neighbour.parameter.value, neighbour.column_role.value)] == 2
    assert on_offer[(flagged.key.parameter.value, flagged.key.column_role.value)] == 2
    assert [v["name"] for v in svc.values()] == sorted(v["name"] for v in svc.values())

    # a value nothing flags: one item per record, in record order
    wanted = (neighbour.parameter, neighbour.column_role)
    listed = svc.items(browse=wanted)
    assert [it["record_id"] for it in listed] == ["11", "12"]
    assert {(it["parameter"], it["role"]) for it in listed} == {
        (wanted[0].value, wanted[1].value)
    }
    assert all(it["flags"] == [] and not it["answered"] for it in listed)
    # a flagged value is listed with its flags
    both = svc.items(browse=(flagged.key.parameter, flagged.key.column_role))
    assert [it["record_id"] for it in both] == ["11", "12"]
    assert all(it["flags"] for it in both)
    # looking adds nothing to the queue and writes nothing
    assert len(svc.queue()) == 2 and read_events(folder / "review") == []

    # an answer keeps the value in the list, marked as answered
    out = svc.answer({"record_id": "11", "key": listed[0]["key"], "answer": "="})
    assert out["ok"] and out["action"] == "as_read"
    listed = svc.items(browse=wanted)
    assert [it["answered"] for it in listed] == [True, False]
    assert listed[0]["mine"]["action"] == "as_read"
    # a value no record holds
    assert svc.items(browse=(P.TLC, R.POST)) == []


def test_a_value_read_from_the_comments_is_shown_on_the_comments_block(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    folder, store = ran_project(tmp_path)
    rec = store.records[0]
    boxed = next(o for o in rec.observations.values() if o.bbox is not None)

    def put(parameter, text: str, bbox) -> ObservationKey:
        k = replace(boxed.key, parameter=parameter, column_role=R.MEASURED)
        rec.observations[k] = replace(
            boxed,
            key=k,
            raw_text=text,
            parsed_value=None,
            parsed_text=text,
            unit=None,
            printed_form=None,
            bbox=bbox,
        )
        return k

    put(P.TECHNICAL_COMMENTS, "Spirometry is normal. Done.", (0.1, 0.6, 0.9, 0.8))
    k = put(P.INTERPRETATION_SPIROMETRY, "normal", None)
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    (it,) = [
        i
        for i in svc.items(browse=(P.INTERPRETATION_SPIROMETRY, R.MEASURED))
        if i["record_id"] == rec.record_id
    ]
    # no box of its own, so the comments block of its page is the picture
    assert it["has_image"] and it["borrowed_box"]
    assert svc.snippet_png(rec.record_id, k.to_string())[:4] == b"\x89PNG"
    assert svc.page_png(rec.record_id, k.to_string())[:4] == b"\x89PNG"
    # a value with its own box says so, and a number with no box borrows nothing
    own = svc.item(rec.record_id, boxed.key.to_string())
    assert own["has_image"] and not own["borrowed_box"]
    bare = replace(boxed.key, parameter=P.TLC, column_role=R.PRE)
    rec.observations[bare] = replace(boxed, key=bare, bbox=None)
    assert not svc.item(rec.record_id, bare.to_string())["has_image"]
    with pytest.raises(ReviewError, match="no box"):
        svc.snippet_png(rec.record_id, bare.to_string())


def test_server_serves_the_values_and_a_browsed_list(served) -> None:
    _folder, svc, _server, client, _done, _t = served
    values = client.json("/values")["values"]
    assert values == svc.values() and values
    v = values[0]
    listed = client.json(f"/items?browse={v['parameter']}:{v['role']}")["items"]
    assert len(listed) == v["n"]
    assert {(it["parameter"], it["role"]) for it in listed} == {
        (v["parameter"], v["role"])
    }
    for bad in ("nonsense", "FEV1:not_a_role", "not_a_parameter:pre"):
        with pytest.raises(urllib.error.HTTPError) as err:
            client.get(f"/items?browse={bad}")
        assert err.value.code == 400
    assert 'id="browse"' in client.get("/classic").read().decode("utf-8")
    # the worklist page lists the same values to read through
    html = client.get("/").read().decode("utf-8")
    assert 'id="value"' in html and "/issues?browse=" in html


def test_a_value_not_found_on_the_page_is_shown_on_the_whole_page_and_answered(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from spirotrace.layouts import build_observation

    folder, store = ran_project(tmp_path)
    rec = store.records[0]
    boxed = next(o for o in rec.observations.values() if o.bbox is not None)
    # the reader's place for a finding it did not find: no text, no box
    k = replace(
        boxed.key, parameter=P.INTERPRETATION_SPIROMETRY, column_role=R.MEASURED
    )
    rec.observations[k] = build_observation(
        k, rec.record_id, 1, "", None, not_on_page=True
    ).observation
    svc = ReviewService(folder, load_settings(folder), store, "KH")
    wanted = (P.INTERPRETATION_SPIROMETRY, R.MEASURED)
    (it,) = [i for i in svc.items(browse=wanted) if i["record_id"] == rec.record_id]
    assert it["value_state"] == "not_on_page" and not it["has_image"]
    # there is no box to cut out, so the whole page is the picture
    whole = svc.page_png(rec.record_id, k.to_string())
    assert whole[:4] == b"\x89PNG"
    assert whole != svc.page_png(rec.record_id, boxed.key.to_string())
    with pytest.raises(ReviewError, match="no box"):
        svc.snippet_png(rec.record_id, k.to_string())
    # what the reviewer reads on the page is typed in like any other answer
    out = svc.answer({"record_id": rec.record_id, "key": it["key"], "answer": "normal"})
    assert out["ok"] and out["action"] == "typed"
    (it,) = [i for i in svc.items(browse=wanted) if i["record_id"] == rec.record_id]
    assert it["answered"] and it["mine"]["value"] == "normal"
    # the page asks for the whole page for such a value
    assert 'one.value_state === "not_on_page"' in review_server.page_html()
    assert 'it.value_state === "not_on_page"' in review_server.page_html("classic.html")
