"""The review worklist: one issue per problem, groups, abnormal results, record
problems marked as seen, several answers saved together. Synthetic only."""

from __future__ import annotations

import threading
import urllib.error
from pathlib import Path
from urllib.parse import quote

import pytest
from checks_helpers import P, R
from test_review import Client
from worklist_helpers import worklist_project

from spirotrace.checks import Flag, Severity
from spirotrace.checks.registry import RULES
from spirotrace.config import load_settings
from spirotrace.pipeline import export_project
from spirotrace.resolve import merge_events
from spirotrace.review import ReviewError, ReviewServer, ReviewService
from spirotrace.review.answers import AnswerError
from spirotrace.review.worklist import GROUPS, abnormal_results, build_issues
from spirotrace.store import read_events, read_seen


def service(folder: Path, store, reviewer: str = "KH") -> ReviewService:
    return ReviewService(folder, load_settings(folder), store, reviewer)


def names(issue) -> list[str]:
    return [f"{k.parameter.value} {k.column_role.value}" for k in issue.keys]


def one(svc: ReviewService, record_id: str, what: str):
    found = [
        i
        for i in svc.issue_list()
        if i.record_id == record_id and what in (i.rule_id, i.title, i.kind)
    ]
    assert len(found) == 1, (what, [i.id for i in found])
    return found[0]


def test_one_issue_per_problem_in_working_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    listed = svc.issue_list()
    # in working order: group, then record
    assert [i.group for i in listed] == sorted(i.group for i in listed)
    # an error on two values is one issue holding both, not two queue items
    error = one(svc, "11", "consistency.fev1_not_above_fvc")
    assert error.group == 1 and names(error) == ["FEV1 post", "FVC post"]
    assert len([it for it in svc.queue() if it.record_id == "11"]) >= 2
    # a post-derive check reaches review: the stated pattern against the numbers
    pattern = one(svc, "11", "free_text.report_pattern_vs_computed")
    assert pattern.group == 2 and "interpretation_pattern free_text" in names(pattern)
    # a value the reader left a place for is to be typed in
    missing = one(svc, "12", "missing")
    assert missing.group == 1 and names(missing) == [
        "interpretation_spirometry measured"
    ]
    # a problem that names no value has nothing to answer: it is marked as seen
    problem = one(svc, "12", "layout.field_not_located")
    assert problem.keys == () and problem.needs_seen and problem.page == 1
    # an abnormal result is listed last, with the value, its limit and its z
    low = one(svc, "11", "FEV1/FVC below the lower limit")
    assert low.group == 5 and low.kind == "abnormal"
    assert names(low) == ["FEV1_FVC pre", "FEV1_FVC lln", "FEV1_FVC z"]
    assert not any(i.done for i in listed)

    out = svc.issues()
    assert [g["name"] for g in out["groups"]] == [name for _, name in GROUPS]
    assert [(g["id"], g["open"]) for g in out["groups"]] == [
        (1, 3),
        (2, 2),
        (3, 0),
        (4, 1),
        (5, 4),
    ]
    assert out["records"] == [
        {"record_id": "11", "open": 4},
        {"record_id": "12", "open": 6},
    ]
    # the list is light: the values come when an issue is opened
    assert all("cells" not in i for i in out["issues"])
    assert {i["n_values"] for i in out["issues"]} == {0, 1, 2, 3}
    # nothing was written by looking
    assert read_events(folder / "review") == []


def test_an_issue_opens_with_every_value_numbered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    error = one(svc, "11", "consistency.fev1_not_above_fvc")
    opened = svc.issue("11", error.id)
    # the title says what is wrong here; the rule's line says why it matters
    assert "FEV1" in opened["title"] and "4" in opened["title"]
    assert opened["why"] == RULES["consistency.fev1_not_above_fvc"].why
    assert [(c["n"], c["name"], c["raw_text"]) for c in opened["cells"]] == [
        (1, "FEV1 · post", "4.00"),
        (2, "FVC · post", "3.00"),
    ]
    assert all(c["key"] and not c["answered"] for c in opened["cells"])
    assert opened["pages"] == [1]
    with pytest.raises(ReviewError, match="unknown issue"):
        svc.issue("12", error.id)
    with pytest.raises(ReviewError, match="unknown issue"):
        svc.issue("11", "no|such|issue")


def test_answers_on_an_issue_are_saved_together_and_settle_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    error = one(svc, "11", "consistency.fev1_not_above_fvc")
    fev1, fvc = (k.to_string() for k in error.keys)
    # a refused answer saves nothing, not even the good one beside it
    with pytest.raises(AnswerError, match="FVC · post"):
        svc.answer_many(
            {
                "record_id": "11",
                "answers": [
                    {"key": fev1, "answer": "="},
                    {"key": fvc, "answer": "three"},
                ],
            }
        )
    assert read_events(folder / "review") == []
    with pytest.raises(ReviewError, match="no answers"):
        svc.answer_many({"record_id": "11", "answers": []})
    with pytest.raises(ReviewError, match="twice"):
        svc.answer_many(
            {
                "record_id": "11",
                "answers": [{"key": fev1, "answer": "="}, {"key": fev1, "answer": "="}],
            }
        )

    out = svc.answer_many(
        {
            "record_id": "11",
            "answers": [{"key": fev1, "answer": "2.00"}, {"key": fvc, "answer": "="}],
            "shown_at": "2026-12-14T10:00:00+13:00",
            "elapsed_ms": 9000,
        }
    )
    assert out == {"ok": True, "actions": ["typed", "as_read"], "answers": 2}
    events = read_events(folder / "review")
    assert [(e.sequence, e.action, e.value) for e in events] == [
        (1, "typed", "2.00"),
        (2, "as_read", ""),
    ]
    assert all(e.shown_at == "2026-12-14T10:00:00+13:00" for e in events)
    # the time was spent on the issue: it is recorded once
    assert [e.elapsed_ms for e in events] == [9000, None]
    assert all("consistency.fev1_not_above_fvc" in e.open_rules for e in events)
    # the corrected FEV1 clears the error: the issue stays listed, done
    again = one(svc, "11", "consistency.fev1_not_above_fvc")
    assert again.done
    assert svc.issues()["groups"][0]["open"] == 2
    # the other record's issue is untouched
    assert not one(svc, "12", "consistency.fev1_not_above_fvc").done

    # a new session starts from the same state
    later = service(folder, store)
    assert one(later, "11", "consistency.fev1_not_above_fvc").done
    opened = later.issue("11", again.id)
    assert [c["mine"]["action"] for c in opened["cells"]] == ["typed", "as_read"]


def test_a_confirmed_issue_is_done_though_its_flag_still_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    pattern = one(svc, "11", "free_text.report_pattern_vs_computed")
    svc.answer_many(
        {
            "record_id": "11",
            "answers": [{"key": k.to_string(), "answer": "="} for k in pattern.keys],
        }
    )
    again = one(svc, "11", "free_text.report_pattern_vs_computed")
    assert again.done and again.id == pattern.id
    # the ratio's z was one of its values, so the abnormal result that shares
    # it is part done: an answer counts wherever the value appears
    low = svc.issue("11", one(svc, "11", "FEV1/FVC below the lower limit").id)
    assert [c["answered"] for c in low["cells"]] == [False, False, True]


def test_correcting_a_value_changes_which_results_are_abnormal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    low = one(svc, "11", "FEV1 below the lower limit")
    z = next(k for k in low.keys if k.column_role is R.Z)
    svc.answer({"record_id": "11", "key": z.to_string(), "answer": "-0.30"})
    assert not [
        i
        for i in svc.issue_list()
        if i.record_id == "11" and i.title == "FEV1 below the lower limit"
    ]
    assert one(svc, "12", "FEV1 below the lower limit")


def test_a_missing_value_is_typed_in_or_confirmed_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    missing = one(svc, "12", "missing")
    opened = svc.issue("12", missing.id)
    assert opened["cells"][0]["value_state"] == "not_on_page"
    svc.answer_many(
        {
            "record_id": "12",
            "answers": [{"key": opened["cells"][0]["key"], "answer": "obstructive"}],
        }
    )
    assert one(svc, "12", "missing").done
    # the typed finding reaches the dataset
    result = export_project(folder, load_settings(folder))
    typed = [
        v
        for k, v in result.resolved.values.items()
        if k.parameter is P.INTERPRETATION_SPIROMETRY
    ]
    assert [(v.status, v.resolved.parsed_text) for v in typed] == [
        ("corrected", "obstructive")
    ]


def test_a_record_problem_is_marked_as_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    problem = one(svc, "12", "layout.field_not_located")
    error = one(svc, "12", "consistency.fev1_not_above_fvc")
    with pytest.raises(ReviewError, match="values to answer"):
        svc.mark_seen({"record_id": "12", "issue": error.id})
    with pytest.raises(ReviewError, match="unknown issue"):
        svc.mark_seen({"record_id": "11", "issue": problem.id})
    assert svc.mark_seen({"record_id": "12", "issue": problem.id}) == {"ok": True}
    svc.mark_seen({"record_id": "12", "issue": problem.id})  # twice: one row
    assert one(svc, "12", "layout.field_not_located").done
    rows = read_seen(folder / "review")
    assert [(r["reviewer"], r["record_id"], r["rule_id"]) for r in rows] == [
        ("KH", "12", "layout.field_not_located")
    ]
    assert rows[0]["issue_id"] == problem.id and rows[0]["session_id"]
    assert rows[0]["flag_key"] == problem.flag_key != ""
    # it is no event: nothing was answered, and the export is as before
    assert read_events(folder / "review") == []
    result = export_project(folder, load_settings(folder))
    assert result.resolved.events_count == 0
    # seen is the reviewer's own: another reviewer still has it open, and a
    # new session of the same reviewer does not
    assert not one(service(folder, store, "AB"), "12", "layout.field_not_located").done
    assert one(service(folder, store), "12", "layout.field_not_located").done


def test_browse_and_single_values_are_issues_of_one_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    out = svc.issues(browse=(P.FVC, R.PRE))
    assert [(i["record_id"], i["kind"], i["title"]) for i in out["issues"]] == [
        ("11", "browse", "FVC · pre"),
        ("12", "browse", "FVC · pre"),
    ]
    # the groups still say what is left of the work
    assert out["groups"][0]["open"] == 3
    opened = svc.issue("11", out["issues"][0]["id"])
    assert [c["raw_text"] for c in opened["cells"]] == ["3.60"]
    svc.answer_many(
        {
            "record_id": "11",
            "answers": [{"key": opened["cells"][0]["key"], "answer": "="}],
        }
    )
    assert [i["done"] for i in svc.issues(browse=(P.FVC, R.PRE))["issues"]] == [
        True,
        False,
    ]
    # every value of a record, for looking one up
    listed = svc.cells("11")
    assert len(listed) == len(store.records[0].observations)
    by_name = {c["name"]: c for c in listed}
    assert by_name["FVC · pre"]["answered"] and by_name["FVC · pre"]["value"] == "3.6"
    assert by_name["FEV1 · post"]["flagged"] == "error"
    assert (
        by_name["FEV1 · pre"]["flagged"] == "" and not by_name["FEV1 · pre"]["answered"]
    )
    assert svc.issue("11", by_name["FEV1 · pre"]["id"])["kind"] == "browse"
    with pytest.raises(ReviewError, match="unknown record"):
        svc.cells("99")


def test_the_classic_queue_is_unchanged_by_the_worklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    # the flag queue lists the raw run's flagged cells only, as before
    assert {f["rule_id"] for it in svc.queue() for f in it.flags} == {
        "consistency.fev1_not_above_fvc"
    }
    assert svc.counts()["items"] == 4


def test_the_server_serves_the_worklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    server = ReviewServer(svc, 0)
    t = threading.Thread(target=lambda: server.serve(open_browser=False), daemon=True)
    t.start()
    try:
        c = Client(server.url)
        out = c.json("/issues")
        assert len(out["issues"]) == 10 and out["groups"][0]["open"] == 3
        error = next(i for i in out["issues"] if i["n_values"] == 2)
        rid, iid = error["record_id"], quote(error["id"], safe="")
        opened = c.json(f"/issue?record={rid}&id={iid}")["issue"]
        assert [x["n"] for x in opened["cells"]] == [1, 2]
        with c.get(f"/issueimage?record={rid}&id={iid}&page=1") as r:
            assert r.headers["Content-Type"] == "image/png"
            assert r.read()[:4] == b"\x89PNG"
        assert len(c.json(f"/cells?record={rid}")["cells"]) == 10
        browsed = c.json("/issues?browse=FVC:pre")["issues"]
        assert [i["kind"] for i in browsed] == ["browse", "browse"]
        code, body = c.post(
            "/answers",
            {
                "record_id": rid,
                "answers": [
                    {"key": opened["cells"][0]["key"], "answer": "2.00"},
                    {"key": opened["cells"][1]["key"], "answer": "bad value"},
                ],
            },
        )
        assert code == 400 and "FVC" in body["error"]
        code, body = c.post(
            "/answers",
            {
                "record_id": rid,
                "answers": [{"key": opened["cells"][0]["key"], "answer": "2.00"}],
            },
        )
        assert code == 200 and body["actions"] == ["typed"]
        problem = next(i for i in out["issues"] if i["needs_seen"])
        code, body = c.post(
            "/seen", {"record_id": problem["record_id"], "issue": problem["id"]}
        )
        assert code == 200 and body == {"ok": True}
        after = c.json("/issues")
        assert sum(1 for i in after["issues"] if i["done"]) == 2
        for bad in (
            "/issue?record=11&id=nope",
            "/cells?record=99",
            f"/issueimage?record={rid}&id={iid}&page=x",
            f"/issueimage?record={rid}&id={iid}&page=7",
        ):
            with pytest.raises(urllib.error.HTTPError) as err:
                c.get(bad)
            code = err.value.code
            assert code == 400, bad
    finally:
        server.stop()
        t.join(5)


def test_every_item_of_the_flag_queue_is_in_an_open_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the worklist replaces the queue as the screen: nothing the queue asked
    # for may be missing from it
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    asked = {(it.record_id, it.key) for it in svc.queue() if not it.answered}
    covered = {(i.record_id, k) for i in svc.issue_list() if not i.done for k in i.keys}
    assert asked and asked <= covered


def test_record_problems_of_one_rule_are_separate_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # two problems of one rule on one record share a flag key (no values to
    # tell them apart): each is its own issue, and an error is not hidden
    # behind a check
    folder, store = worklist_project(tmp_path, monkeypatch)
    extra = [
        Flag(
            "layout.table_not_found",
            "layout",
            sev,
            "12",
            (),
            1,
            f"table not found: {t}",
        )
        for t, sev in (("spirometry", Severity.ERROR), ("lung volumes", Severity.CHECK))
    ]
    assert extra[0].flag_key == extra[1].flag_key
    store.flags.extend(extra)
    svc = service(folder, store)
    found = [i for i in svc.issue_list() if i.rule_id == "layout.table_not_found"]
    assert sorted((i.title, i.severity, i.group) for i in found) == [
        ("table not found: lung volumes", "check", 4),
        ("table not found: spirometry", "error", 1),
    ]
    assert len({i.id for i in svc.issue_list()}) == len(svc.issue_list())
    # marking one as seen leaves the other open
    svc.mark_seen({"record_id": "12", "issue": found[0].id})
    again = {i.id: i.done for i in svc.issue_list() if i.rule_id == found[0].rule_id}
    assert again == {found[0].id: True, found[1].id: False}


def test_issue_ids_are_short_and_the_same_in_a_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    first = [i.id for i in service(folder, store).issue_list()]
    assert first == [i.id for i in service(folder, store).issue_list()]
    assert all(len(i) == 18 and "|" not in i for i in first)


def test_a_failed_write_saves_none_of_the_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    error = one(svc, "11", "consistency.fev1_not_above_fvc")
    answers = [{"key": k.to_string(), "answer": "="} for k in error.keys]

    def refuse(*_a, **_k):
        raise PermissionError("locked")

    monkeypatch.setattr("spirotrace.review.server.append_events", refuse)
    with pytest.raises(ReviewError, match="nothing was saved"):
        svc.answer_many({"record_id": "11", "answers": answers})
    assert read_events(folder / "review") == [] and svc.answers == 0
    assert not one(svc, "11", "consistency.fev1_not_above_fvc").done
    monkeypatch.undo()
    # the cells are free again: the same save goes through, once
    svc.answer_many({"record_id": "11", "answers": answers})
    assert [e.sequence for e in read_events(folder / "review")] == [1, 2]


def test_a_withdrawn_answer_reopens_the_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    missing = one(svc, "12", "missing")
    key = missing.keys[0].to_string()
    svc.answer_many({"record_id": "12", "answers": [{"key": key, "answer": "normal"}]})
    assert one(svc, "12", "missing").done
    svc.answer_many(
        {"record_id": "12", "answers": [{"key": key, "answer": "withdraw"}]}
    )
    assert not one(svc, "12", "missing").done


def test_a_value_not_found_is_still_offered_when_its_flag_has_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _folder, store = worklist_project(tmp_path, monkeypatch)
    rec = store.by_id()["12"]
    place = next(
        k for k in rec.observations if k.parameter is P.INTERPRETATION_SPIROMETRY
    )
    other = next(k for k in rec.observations if k.parameter is P.FVC)
    # a raw-run flag named the place and another value; it is no longer open
    store.flags.append(
        Flag(
            "consistency.made_up",
            "consistency",
            Severity.CHECK,
            "12",
            (place, other),
            1,
            "x",
        )
    )
    issues = build_issues(store, {}, merge_events([]), "KH")
    naming = [(i.kind, i.done) for i in issues if place in i.keys]
    assert ("flag", True) in naming and ("missing", False) in naming


def test_core_only_lists_only_issues_on_core_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = ReviewService(
        folder,
        load_settings(folder),
        store,
        "KH",
        core_fields=((P.FEV1, R.POST),),
        core_only=True,
    )
    listed = svc.issue_list()
    assert listed and all(i.core for i in listed)
    assert {i.rule_id for i in listed} == {"consistency.fev1_not_above_fvc"}


def test_an_unreadable_seen_file_does_not_stop_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, store = worklist_project(tmp_path, monkeypatch)
    (folder / "review").mkdir(exist_ok=True)
    (folder / "review" / "seen_KH.csv").write_bytes(b"")
    said: list[str] = []
    svc = ReviewService(folder, load_settings(folder), store, "KH", notice=said.append)
    assert svc.seen == set()
    assert any("seen-marks file" in m for m in said) and "KH" not in " ".join(said)
    # and it is usable again once a mark is written
    problem = one(svc, "12", "layout.field_not_located")
    svc.mark_seen({"record_id": "12", "issue": problem.id})
    assert one(service(folder, store), "12", "layout.field_not_located").done


def test_dlco_and_kco_below_the_limit_are_listed_by_the_derive_rule() -> None:
    from checks_helpers import cells

    from spirotrace.config import default_settings
    from spirotrace.resolve import resolve_records
    from spirotrace.store import RawStore

    def listed(spec) -> list[str]:
        rec = cells(spec, "11")
        store = RawStore(records=[rec])
        resolved = resolve_records(store, merge_events([]), default_settings())
        return [a.name for a in abnormal_results({}, dict(resolved.values))]

    low = {(P.DLCO, R.MEASURED): "5.0", (P.DLCO, R.LLN): "6.0", (P.DLCO, R.Z): "-2.00"}
    assert listed(low) == ["below_lln_DLCO"]
    normal = {
        (P.DLCO, R.MEASURED): "7.0",
        (P.DLCO, R.LLN): "6.0",
        (P.DLCO, R.Z): "-0.50",
    }
    assert listed(normal) == []
    # values an open error names are not judged (here the limit and z disagree)
    odd = {(P.DLCO, R.MEASURED): "7.0", (P.DLCO, R.LLN): "6.0", (P.DLCO, R.Z): "-2.00"}
    assert listed(odd) == []
    # without a z-score, the value against the printed limit
    assert listed({(P.KCO, R.MEASURED): "1.0", (P.KCO, R.LLN): "1.2"}) == [
        "below_lln_KCO"
    ]
    assert listed({(P.KCO, R.MEASURED): "1.3", (P.KCO, R.LLN): "1.2"}) == []
    # a high RV/TLC is not listed: no upper threshold is defined for it
    high = {
        (P.RV_TLC, R.MEASURED): "0.60",
        (P.RV_TLC, R.ULN): "0.45",
        (P.RV_TLC, R.Z): "3.00",
    }
    assert listed(high) == []


def test_an_answer_on_a_reading_that_changed_is_open_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun read the value differently after it was confirmed as read: the
    confirmation must not pass to the new number, in review or at export."""
    from dataclasses import replace

    from spirotrace.store import write_raw

    folder, store = worklist_project(tmp_path, monkeypatch)
    svc = service(folder, store)
    pattern = one(svc, "11", "free_text.report_pattern_vs_computed")
    svc.answer_many(
        {
            "record_id": "11",
            "answers": [{"key": k.to_string(), "answer": "="} for k in pattern.keys],
        }
    )
    svc.close()
    # the next run reads one of those values differently
    changed = next(k for k in pattern.keys if store.observations()[k].raw_text)
    rec = next(r for r in store.records if changed in r.observations)
    old = rec.observations[changed]
    rec.observations[changed] = replace(old, raw_text=old.raw_text + "9")
    kept = ("written_at", "store_schema_version", "code_version")
    write_raw(
        folder / "outputs" / "raw",
        store,
        {k: v for k, v in store.stamp.items() if k not in kept},
    )
    lines: list[str] = []
    again = ReviewService(
        folder, load_settings(folder), store, "KH", notice=lines.append
    )
    assert len(again.stale) == 1 and any("set aside" in x for x in lines)
    reopened = one(again, "11", "free_text.report_pattern_vs_computed")
    assert not reopened.done
    again.close()
    out: list[str] = []
    result = export_project(folder, load_settings(folder), console=out.append)
    assert len(result.resolved.stale) == 1
    assert result.resolved.values[changed].last_event_id == ""
    assert any(x.startswith("answers set aside: 1") for x in out)
