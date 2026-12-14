"""The local review app: one page, served on 127.0.0.1 only.

``spirotrace review`` builds the queue from ``outputs/raw/`` and the events so
far, serves one HTML page with inline script, renders the flagged cell's
snippet on demand from the report's PDF, validates each answer server-side,
appends it to the reviewer's event file and reruns the record's rules so
neighbouring items clear or appear at once. Timing is recorded per answer
(``shown_at``, ``elapsed_ms``) and per session (wall-clock start and end in
``sessions_<initials>.csv``). Console output is counts only; the server never
logs a request line (they carry record ids).

Rerun scope (G2 answer 7): the record rules on every answer; the gli rules
only when the answered key is a gli input and a bridge is configured; the
cohort rules at export. Flags of a layer not rerun are kept from before, and
so are the gli flags when R is configured but its run fails: a run that
produced nothing says nothing about the values.

The page works from the worklist (``worklist.py``): one issue per problem with
every value it involves, in working groups. The post-derive rules (stated
pattern against the computed one, the bronchodilator statement) and the
abnormal results are worked out here too, from the same resolved values the
export uses, without R: at the start and for a record after each answer. The
flag queue of the earlier page is still served, at ``/classic``.
"""

from __future__ import annotations

import dataclasses
import io
import json
import threading
import uuid
import webbrowser
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageDraw, ImageFont

from spirotrace import __version__
from spirotrace.checks import Flag, Severity
from spirotrace.config import Settings
from spirotrace.derive import derive_records
from spirotrace.ingest import render_page
from spirotrace.ingest.second_ocr import crop_box
from spirotrace.model import (
    ColumnRole,
    ModelError,
    ObservationKey,
    Page,
    Parameter,
    ValueState,
)
from spirotrace.resolve import (
    Resolved,
    apply_event,
    live_events,
    merge_events,
    resolve_records,
)
from spirotrace.rspiro import RspiroBridge
from spirotrace.store import (
    Event,
    RawStore,
    append_events,
    append_seen,
    append_session,
    new_event_id,
    next_sequence,
    now_iso,
    read_events,
    read_seen,
    reviewer_as_written,
)

from .answers import AnswerError, parse_answer
from .pageview import build_page_view
from .queue import (
    QUEUED_SEVERITIES,
    CoreField,
    QueueItem,
    box_source,
    build_queue,
    is_gli_input,
    raw_open_flags,
    record_sort_key,
    shown_value,
)
from .worklist import (
    Abnormal,
    Issue,
    abnormal_results,
    build_issues,
    cell_name,
    group_counts,
)

REPORTS_DIR = "reports"
REVIEW_DIR = "review"
SNIPPET_DPI = 300
SNIPPET_MARGIN = 1.5
"""Margin around the cell, in cell heights."""
SNIPPET_MARGIN_MOST = 0.04
"""The margin around a cell is never more than this share of the page height."""
PAGE_VIEW_WIDTH = 1400
PAGE_IMAGE_WIDTH = 2000
"""The page view's image: wide enough to read small print when zoomed in."""
PAGE_CACHE = 4
"""Rendered pages kept in memory (the last few looked at)."""
ISSUE_MARGIN = 2.5
"""Margin around an issue's values on its picture, in cell heights."""
ISSUE_BADGE = 44
"""Diameter in pixels (at the snippet's 300 dpi) of the number beside a box."""
BOX_COLOUR = (220, 40, 40)
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")

Console = Callable[[str], None]


class ReviewError(RuntimeError):
    """A request the service refuses (shown to the reviewer, never fatal)."""


@dataclass(slots=True)
class ReviewService:
    """The queue's state for one server session; thread-safe through one lock."""

    project_dir: Path
    settings: Settings
    store: RawStore
    reviewer: str
    bridge: RspiroBridge | None = None
    core_fields: tuple[CoreField, ...] = ()
    core_only: bool = False
    render: Callable[[bytes, int, int, int], Image.Image] = render_page
    notice: Console | None = None
    """Told what the start is doing and what did not run (counts only)."""
    events: list[Event] = field(default_factory=list)
    open_flags: dict[str, list[Flag]] = field(default_factory=dict)
    derived_flags: dict[str, list[Flag]] = field(default_factory=dict)
    """Each record's open flags of the post-derive rules, worked out here."""
    abnormal: dict[str, list[Abnormal]] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    """Ids of the record problems this reviewer marked as seen."""
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: str = field(default_factory=now_iso)
    answers: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _render_lock: threading.Lock = field(default_factory=threading.Lock)
    stale: list[Event] = field(default_factory=list)
    _in_flight: set[str] = field(default_factory=set)
    _pages: OrderedDict[tuple[str, int], Image.Image] = field(
        default_factory=OrderedDict
    )
    _page_rows: dict[tuple[str, int], Page] = field(default_factory=dict)
    _closed: bool = False

    def __post_init__(self) -> None:
        self._page_rows = {(p.file_hash, p.page): p for p in self.store.pages}
        self.reviewer = reviewer_as_written(
            self.project_dir / REVIEW_DIR, self.reviewer
        )
        # an answer that accepted a reading the store no longer holds is as if
        # not given: its value is open again (the event stays in its file)
        self.events, self.stale = live_events(
            read_events(self.project_dir / REVIEW_DIR), self.store
        )
        self.seen = {
            r["issue_id"]
            for r in read_seen(
                self.project_dir / REVIEW_DIR, self.notice or (lambda _m: None)
            )
            if r["reviewer"] == self.reviewer
        }
        if self.stale:
            n = len(self.stale)
            (self.notice or (lambda _m: None))(
                f"{n} earlier answer{'' if n == 1 else 's'} set aside: the value "
                "was read differently after the answer, so it is open again"
            )
        merged = merge_events(self.events)
        if merged.count == 0:
            self.open_flags = raw_open_flags(self.store)
            # no answers: the raw run's flags stand, and the values are
            # resolved (without R) only for the derived checks below
            resolved = resolve_records(self.store, merged, self.settings)
        else:
            # answers from earlier sessions: the queue starts from the rerun
            say = self.notice or (lambda _m: None)
            n = merged.count
            say(
                f"rerunning the rules over {n} answer{'' if n == 1 else 's'} so far"
                + (" (the GLI recalculation in R)" if self.bridge else "")
            )
            resolved = resolve_records(
                self.store, merged, self.settings, bridge=self.bridge
            )
            self.open_flags = {
                r.record_id: resolved.open_flags(r.record_id)
                for r in self.store.records
            }
            # no R, or R failed: the gli flags were not rerun, and resolve keeps
            # the raw run's standing (a failed run must not read as flags cleared)
            if self.bridge is not None and resolved.check.rules_not_run:
                say(
                    f"rspiro did not run ({resolved.check.not_run_reason}): "
                    "gli flags kept as run"
                )
        self._derive(resolved)
        # review time starts when the queue is ready, not while R recalculates
        self.started = now_iso()

    # --- the queue ------------------------------------------------------------------

    def _derive(self, resolved: Resolved) -> None:
        """The post-derive flags and the abnormal results of the resolved
        records, as the export works them out; no R (the recalculated rows are
        the export's)."""
        run = derive_records(resolved, self.settings)
        ids = [rec.record_id for rec in resolved.records]
        flags: dict[str, list[Flag]] = {rid: [] for rid in ids}
        for f in run.flags:
            if f.severity in QUEUED_SEVERITIES:
                flags.setdefault(f.record_id, []).append(f)
        rows: dict[str, dict[str, Any]] = {rid: {} for rid in ids}
        for row in run.rows:
            rows.setdefault(row.record_id, {})[row.name] = row
        values: dict[str, dict[ObservationKey, Any]] = {rid: {} for rid in ids}
        for key, value in resolved.values.items():
            values.setdefault(value.observation.record_id, {})[key] = value
        abnormal = {rid: abnormal_results(rows[rid], values[rid]) for rid in ids}
        with self._lock:
            self.derived_flags.update(flags)
            self.abnormal.update(abnormal)

    def _flags(self) -> dict[str, list[Flag]]:
        """Each record's open flags, the post-derive ones included (lock held)."""
        return {
            rec.record_id: [
                *self.open_flags.get(rec.record_id, ()),
                *self.derived_flags.get(rec.record_id, ()),
            ]
            for rec in self.store.records
        }

    def queue(self) -> list[QueueItem]:
        with self._lock:
            return build_queue(
                self.store,
                self.open_flags,
                merge_events(self.events),
                self.reviewer,
                self.core_fields,
                core_only=self.core_only,
            )

    def values(self) -> list[dict[str, Any]]:
        """Every value the records hold that can be browsed: its name and how
        many cells there are of it (a trial column counts once per trial)."""
        n: Counter[tuple[Parameter, ColumnRole]] = Counter(
            (key.parameter, key.column_role)
            for rec in self.store.records
            for key in rec.observations
        )
        listed = [
            {
                "parameter": parameter.value,
                "role": role.value,
                "name": f"{parameter.value} · {role.value}",
                "n": count,
            }
            for (parameter, role), count in n.items()
        ]
        return sorted(listed, key=lambda v: str(v["name"]).lower())

    def browse(self, parameter: Parameter, role: ColumnRole) -> list[QueueItem]:
        """One value for every record that holds it, in record order, flagged or
        not and answered or not: for reading through a single value (the
        interpretation, say) across the whole dataset. Nothing joins the queue;
        an answer given here is an ordinary event."""
        keys = [
            key
            for rec in self.store.records
            for key in rec.observations
            if key.parameter is parameter and key.column_role is role
        ]
        wanted = set(keys)
        with self._lock:
            q = build_queue(
                self.store,
                self.open_flags,
                merge_events(self.events),
                self.reviewer,
                self.core_fields,
                also=keys,
            )
        listed = [it for it in q if it.key in wanted]
        listed.sort(
            key=lambda it: (
                record_sort_key(it.record_id),
                it.page,
                it.key.display_position,
            )
        )
        return listed

    def items(
        self,
        *,
        show_answered: bool = False,
        still_error: bool = False,
        browse: tuple[Parameter, ColumnRole] | None = None,
    ) -> list[dict[str, Any]]:
        """The queue as JSON: unanswered items, all items, or the still-an-error list.

        ``still_error`` lists every cell an error rule still names after the
        answers, answered or not: an answered one is in the dataset with its
        error on record, an unanswered one is blank. ``browse`` lists one value
        for every record instead of the queue (see :meth:`browse`).
        """
        if browse is not None:
            return [it.to_json() for it in self.browse(*browse)]
        if still_error:
            return [it.to_json() for it in self.queue() if it.open_severity == "error"]
        return [it.to_json() for it in self.queue() if show_answered or not it.answered]

    def item(self, record_id: str, key_string: str) -> dict[str, Any]:
        """One cell of a record as a queue item, whether or not anything flags it.

        A confirmed value can still break an error rule because a neighbour on
        its row was misread without any rule noticing; the page opens that
        neighbour through here and the reviewer corrects it like any item.
        """
        _rec, key = self._lookup(record_id, key_string)
        with self._lock:
            q = build_queue(
                self.store,
                self.open_flags,
                merge_events(self.events),
                self.reviewer,
                self.core_fields,
                also=[key],
            )
        return next(
            it.to_json() for it in q if it.record_id == record_id and it.key == key
        )

    def counts(self) -> dict[str, int]:
        q = self.queue()
        return {
            "items": len(q),
            "open": sum(1 for it in q if not it.answered),
            "still_error": sum(1 for it in q if it.open_severity == "error"),
            "core": sum(1 for it in q if it.core),
            "records": len({it.record_id for it in q}),
            "answers": self.answers,
        }

    def status(self) -> dict[str, Any]:
        return {
            "reviewer": self.reviewer,
            "session_id": self.session_id,
            "started": self.started,
            "core_only": self.core_only,
            "has_core_fields": bool(self.core_fields),
            **self.counts(),
        }

    # --- answers --------------------------------------------------------------------

    def _lookup(self, record_id: str, key_string: str) -> tuple[Any, ObservationKey]:
        rec = self.store.by_id().get(record_id)
        if rec is None:
            raise ReviewError("unknown record")
        try:
            key = ObservationKey.from_string(key_string)
        except (ModelError, ValueError) as exc:
            raise ReviewError(f"bad key: {exc}") from exc
        if key not in rec.observations:
            raise ReviewError("unknown cell for this record")
        return rec, key

    def answer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate, append the event, rerun the record; the new counts come back."""
        out = self._answer_cells(
            str(payload.get("record_id", "")),
            [(str(payload.get("key", "")), str(payload.get("answer", "")))],
            str(payload.get("shown_at", "")),
            payload.get("elapsed_ms"),
        )
        return {"ok": True, "action": out[0], **self.counts()}

    def answer_many(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Answers on several values of one record, saved together.

        An issue names every value it involves; the reviewer answers them in
        one go. Each is its own event, as if given one by one. All are checked
        before any is written, so a refused answer saves nothing, and the
        record's rules are rerun once.
        """
        given = payload.get("answers")
        if not isinstance(given, list) or not given:
            raise ReviewError("no answers given")
        pairs = []
        for a in given:
            if not isinstance(a, dict):
                raise ReviewError("each answer must be an object")
            pairs.append((str(a.get("key", "")), str(a.get("answer", ""))))
        if len({k for k, _ in pairs}) != len(pairs):
            raise ReviewError("a value was answered twice")
        actions = self._answer_cells(
            str(payload.get("record_id", "")),
            pairs,
            str(payload.get("shown_at", "")),
            payload.get("elapsed_ms"),
        )
        return {"ok": True, "actions": actions, "answers": self.answers}

    def _answer_cells(
        self,
        record_id: str,
        pairs: Sequence[tuple[str, str]],
        shown_at: str,
        elapsed: Any,
    ) -> list[str]:
        elapsed_ms = int(elapsed) if isinstance(elapsed, (int, float)) else None
        found = [(self._lookup(record_id, ks), ks, text) for ks, text in pairs]
        key_strings = [ks for _, ks, _ in found]
        with self._lock:
            if any(ks in self._in_flight for ks in key_strings):
                raise ReviewError("that cell is being saved; wait a moment")
            self._in_flight.update(key_strings)
        try:
            merged = merge_events(self.events)
            review_dir = self.project_dir / REVIEW_DIR
            sequence = next_sequence(review_dir, self.reviewer)
            with self._lock:
                open_now = self._flags().get(record_id, [])
            events: list[Event] = []
            for n, ((rec, key), key_string, text) in enumerate(found):
                obs = rec.observations[key]
                mine = merged.latest.get(key_string, {}).get(self.reviewer)
                try:
                    answer = parse_answer(text, key, has_own_answer=mine is not None)
                except AnswerError as exc:
                    if len(found) == 1:
                        raise
                    raise AnswerError(f"{cell_name(key)}: {exc}") from exc
                open_rules = " ".join(
                    sorted({f.rule_id for f in open_now if key in f.keys})
                )
                event = Event(
                    new_event_id(),
                    sequence + n,
                    now_iso(),
                    self.reviewer,
                    record_id,
                    key_string,
                    answer.action,
                    answer.value,
                    before_raw=obs.raw_text,
                    before_value=shown_value(obs),
                    note=answer.note,
                    open_rules=open_rules,
                    shown_at=shown_at,
                    # the time was spent on the issue, not on each of its values
                    elapsed_ms=elapsed_ms if n == 0 else None,
                    source="app",
                    tool_version=__version__,
                    template_id=key.template_id,
                    template_version=str(obs.template_version),
                )
                if answer.action != "withdraw":
                    # the events file is append-only: an answer the model refuses
                    # must not reach it, or every later export fails on that row
                    try:
                        apply_event(obs, event)
                    except ValueError as exc:
                        raise ReviewError(
                            "that answer cannot be applied to this cell; nothing saved"
                        ) from exc
                events.append(event)
            # one write for the whole save: a failed write leaves no answer of
            # it on file, so the reviewer can save again without doubling any
            try:
                append_events(review_dir, events)
            except OSError as exc:
                raise ReviewError(
                    "the answers could not be written to the events file; "
                    "nothing was saved"
                ) from exc
            with self._lock:
                self.events.extend(events)
                self.answers += len(events)
            self._rerun(record_id, [key for (_rec, key), _ks, _text in found])
        finally:
            with self._lock:
                self._in_flight.difference_update(key_strings)
        return [e.action for e in events]

    def mark_seen(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Mark a record problem (a flag that names no value) as seen.

        Nothing is answered and no event is written: the mark goes to the
        reviewer's ``seen`` file and only takes the problem off the worklist.
        """
        record_id = str(payload.get("record_id", ""))
        issue_id = str(payload.get("issue", ""))
        issue = self._issue(record_id, issue_id)
        if not issue.needs_seen:
            raise ReviewError("this issue has values to answer; answer them instead")
        with self._lock:
            if issue_id in self.seen:
                return {"ok": True}
            try:
                append_seen(
                    self.project_dir / REVIEW_DIR,
                    self.reviewer,
                    record_id,
                    issue_id,
                    issue.flag_key,
                    issue.rule_id,
                    now_iso(),
                    self.session_id,
                )
            except OSError as exc:
                raise ReviewError("the mark could not be written") from exc
            self.seen.add(issue_id)
        return {"ok": True}

    def _rerun(self, record_id: str, keys: Iterable[ObservationKey]) -> None:
        """The record's rules over its resolved values; layers not rerun are kept."""
        bridge = self.bridge if any(is_gli_input(k) for k in keys) else None
        with self._lock:
            merged = merge_events(self.events)
            previous = list(self.open_flags.get(record_id, ()))
        # without R for this rerun the record's gli flags stand as they last were
        # (open ones as kept below, confirmations as run), not as the raw run's
        carry = [f for f in previous if f.layer == "gli"] + [
            f
            for f in self.store.flags
            if f.record_id == record_id and f.severity is Severity.CONFIRM
        ]
        resolved = resolve_records(
            self.store,
            merged,
            self.settings,
            bridge=bridge,
            record_ids=[record_id],
            carry=carry,
        )
        # the gli rules did not run when no bridge was asked for or R failed
        gli_not_run = bridge is None or bool(resolved.check.rules_not_run)
        kept_layers = {"cohort"} | ({"gli"} if gli_not_run else set())
        fresh = [
            f for f in resolved.open_flags(record_id) if f.layer not in kept_layers
        ]
        kept = [f for f in previous if f.layer in kept_layers]
        with self._lock:
            self.open_flags[record_id] = fresh + kept
        self._derive(resolved)

    # --- the worklist ---------------------------------------------------------------

    def issue_list(self) -> list[Issue]:
        with self._lock:
            return build_issues(
                self.store,
                self._flags(),
                merge_events(self.events),
                self.reviewer,
                self.core_fields,
                seen=self.seen,
                abnormal=self.abnormal,
                core_only=self.core_only,
            )

    def issues(
        self, *, browse: tuple[Parameter, ColumnRole] | None = None
    ) -> dict[str, Any]:
        """The worklist as JSON: every issue without its values (they come with
        :meth:`issue` when one is opened), the groups with what is left in
        each, and what is left on each record. ``browse`` lists one value for
        every record that holds it instead."""
        listed = self.issue_list()
        left: Counter[str] = Counter(i.record_id for i in listed if not i.done)
        out: dict[str, Any] = {
            "groups": group_counts(listed),
            "records": [
                {"record_id": rec.record_id, "open": left.get(rec.record_id, 0)}
                for rec in sorted(
                    self.store.records, key=lambda r: record_sort_key(r.record_id)
                )
            ],
            "answers": self.answers,
            "reviewer": self.reviewer,
            "core_only": self.core_only,
        }
        if browse is None:
            out["issues"] = [i.to_json() for i in listed]
        else:
            out["issues"] = [
                self._cell_issue(it.record_id, it.key, it.answered).to_json()
                for it in self.browse(*browse)
            ]
        return out

    def _cell_issue(self, record_id: str, key: ObservationKey, answered: bool) -> Issue:
        """One value on its own, as an issue: browsed, or opened to check it."""
        return Issue(
            id=f"browse|{record_id}|{key.to_string()}",
            kind="browse",
            group=0,
            record_id=record_id,
            title=cell_name(key),
            why="Looked up to check. Any open check on it is listed under its name.",
            keys=(key,),
            page=key.page,
            done=answered,
        )

    def _issue(self, record_id: str, issue_id: str) -> Issue:
        if issue_id.startswith("browse|"):
            _kind, _, rest = issue_id.partition("|")
            rid, _, key_string = rest.partition("|")
            if rid != record_id:
                raise ReviewError("unknown issue")
            _rec, key = self._lookup(record_id, key_string)
            with self._lock:
                merged = merge_events(self.events)
            answered = self.reviewer in merged.latest.get(key_string, {})
            return self._cell_issue(record_id, key, answered)
        for issue in self.issue_list():
            if issue.id == issue_id and issue.record_id == record_id:
                return issue
        raise ReviewError("unknown issue")

    def issue(self, record_id: str, issue_id: str) -> dict[str, Any]:
        """One issue with every value it involves, numbered as on its picture."""
        issue = self._issue(record_id, issue_id)
        rec = self.store.by_id()[record_id]
        # the queue's item for each value, built for this record alone
        one = dataclasses.replace(
            self.store,
            records=[rec],
            flags=[f for f in self.store.flags if f.record_id == record_id],
        )
        with self._lock:
            q = build_queue(
                one,
                {record_id: self._flags().get(record_id, [])},
                merge_events(self.events),
                self.reviewer,
                self.core_fields,
                also=issue.keys,
            )
        by_key = {it.key: it for it in q}
        cells = []
        for n, key in enumerate(issue.keys, start=1):
            cell = by_key[key].to_json()
            cell["n"] = n
            cell["name"] = cell_name(key)
            cells.append(cell)
        return {**issue.to_json(), "cells": cells}

    def cells(self, record_id: str) -> list[dict[str, Any]]:
        """Every value of a record, in page order: the look-up list."""
        rec = self.store.by_id().get(record_id)
        if rec is None:
            raise ReviewError("unknown record")
        with self._lock:
            merged = merge_events(self.events)
            flags = self._flags().get(record_id, [])
        flagged: dict[ObservationKey, str] = {}
        for f in flags:
            if f.severity not in QUEUED_SEVERITIES:
                continue
            for k in f.keys:
                if flagged.get(k) != "error":
                    flagged[k] = f.severity.value
        out = []
        for key, obs in rec.observations.items():
            mine = merged.latest.get(key.to_string(), {}).get(self.reviewer)
            out.append(
                {
                    "id": f"browse|{record_id}|{key.to_string()}",
                    "key": key.to_string(),
                    "name": cell_name(key),
                    "page": key.page,
                    "value": shown_value(obs),
                    "value_state": obs.value_state.value,
                    "flagged": flagged.get(key, ""),
                    "answered": mine is not None,
                    "_at": (0.0, 0.0)
                    if obs.bbox is None
                    else (obs.bbox[1], obs.bbox[0]),
                }
            )
        out.sort(key=lambda c: (c["page"], c["_at"], c["name"]))
        for c in out:
            del c["_at"]
        return out

    # --- images ---------------------------------------------------------------------

    def _page_image(self, file_hash: str, page_no: int) -> tuple[Image.Image, Page]:
        page = self._page_rows.get((file_hash, page_no))
        if page is None:
            raise ReviewError("no page row for this page")
        name = self.store.file_names.get(file_hash)
        if not name:
            raise ReviewError("the report file name is not in the store")
        path = self.project_dir / REPORTS_DIR / name
        with self._render_lock:
            cached = self._pages.get((file_hash, page_no))
            if cached is not None:
                self._pages.move_to_end((file_hash, page_no))
                return cached, page
            if not path.is_file():
                raise ReviewError("the report is not in reports/ any more")
            img = self.render(
                path.read_bytes(), page_no - 1, SNIPPET_DPI, page.rotation
            ).convert("RGB")
            self._pages[(file_hash, page_no)] = img
            while len(self._pages) > PAGE_CACHE:
                self._pages.popitem(last=False)
            return img, page

    def _cell_box(
        self, record_id: str, key_string: str
    ) -> tuple[Image.Image, tuple[int, int, int, int]]:
        rec, key = self._lookup(record_id, key_string)
        shown = box_source(rec, key)
        if shown is None:
            raise ReviewError("this cell has no box on the page")
        img, page = self._page_image(key.file_hash, key.page)
        return img, crop_box(shown, page, img.size, margin_x=0, margin_y=0)

    def snippet_png(self, record_id: str, key_string: str) -> bytes:
        """The cell with a margin of 1.5 cell heights around it, boxed."""
        img, (x0, y0, x1, y1) = self._cell_box(record_id, key_string)
        w, h = img.size
        # a comments block is tall: its margin is capped, or the crop is the page
        m = int(max(8, min((y1 - y0) * SNIPPET_MARGIN, h * SNIPPET_MARGIN_MOST)))
        crop = img.crop(
            (max(0, x0 - m), max(0, y0 - m), min(w, x1 + m), min(h, y1 + m))
        )
        draw = ImageDraw.Draw(crop)
        ox, oy = x0 - max(0, x0 - m), y0 - max(0, y0 - m)
        draw.rectangle(
            (ox - 2, oy - 2, ox + (x1 - x0) + 2, oy + (y1 - y0) + 2),
            outline=BOX_COLOUR,
            width=3,
        )
        return _png(crop)

    def page_png(self, record_id: str, key_string: str) -> bytes:
        """The whole page, scaled down, with the cell boxed.

        A value with no box (one the reader did not find on the page, say) gets
        the page with nothing drawn on it: the reviewer reads it there and types
        it in.
        """
        rec, key = self._lookup(record_id, key_string)
        if box_source(rec, key) is None:
            img, _page = self._page_image(key.file_hash, key.page)
            page = img.copy()
        else:
            img, (x0, y0, x1, y1) = self._cell_box(record_id, key_string)
            page = img.copy()
            ImageDraw.Draw(page).rectangle(
                (x0 - 6, y0 - 6, x1 + 6, y1 + 6), outline=BOX_COLOUR, width=6
            )
        w, h = page.size
        if w > PAGE_VIEW_WIDTH:
            page = page.resize((PAGE_VIEW_WIDTH, int(h * PAGE_VIEW_WIDTH / w)))
        return _png(page)

    def issue_png(self, record_id: str, issue_id: str, page_no: int) -> bytes:
        """The part of a page that holds an issue's values, each boxed and
        numbered as in the issue's list, from the page's left edge so the
        labels of their rows show. A page none of them has a box on is given
        whole, with nothing drawn."""
        issue = self._issue(record_id, issue_id)
        rec = self.store.by_id()[record_id]
        if page_no not in {k.page for k in issue.keys} and page_no != issue.page:
            raise ReviewError(f"no page {page_no} in this issue")
        img, page = self._page_image(rec.record.file_hash, page_no)
        boxes: list[tuple[int, tuple[int, int, int, int]]] = []
        drawn: Counter[tuple[int, int, int, int]] = Counter()
        for n, key in enumerate(issue.keys, start=1):
            # a value the reader did not find may be anywhere on the page: it
            # gets no box, and alone it gets the whole page
            if (
                key.page != page_no
                or rec.observations[key].value_state is ValueState.NOT_ON_PAGE
            ):
                continue
            shown = box_source(rec, key)
            if shown is None:
                continue
            box = crop_box(shown, page, img.size, margin_x=0, margin_y=0)
            boxes.append((n, box))
        w, h = img.size
        if not boxes:
            out = img.copy()
            if w > PAGE_VIEW_WIDTH:
                out = out.resize((PAGE_VIEW_WIDTH, int(h * PAGE_VIEW_WIDTH / w)))
            return _png(out)
        tall = min(b[3] - b[1] for _, b in boxes)
        m = int(max(8, min(tall * ISSUE_MARGIN, h * SNIPPET_MARGIN_MOST)))
        left = 0
        top = max(0, min(b[1] for _, b in boxes) - m)
        right = min(w, max(b[2] for _, b in boxes) + m)
        bottom = min(h, max(b[3] for _, b in boxes) + m)
        crop = img.crop((left, top, right, bottom))
        draw = ImageDraw.Draw(crop)
        font = _badge_font()
        for n, (x0, y0, x1, y1) in boxes:
            x0, x1, y0, y1 = x0 - left, x1 - left, y0 - top, y1 - top
            if (x0, y0, x1, y1) not in drawn:
                draw.rectangle(
                    (x0 - 2, y0 - 2, x1 + 2, y1 + 2), outline=BOX_COLOUR, width=3
                )
            # values that share one box (read out of the same comments block)
            # get their numbers side by side
            shared = drawn[(x0, y0, x1, y1)]
            drawn[(x0, y0, x1, y1)] += 1
            bx = max(0, x0 - ISSUE_BADGE - 4) + shared * (ISSUE_BADGE + 2)
            by = max(0, y0 - 2)
            draw.ellipse((bx, by, bx + ISSUE_BADGE, by + ISSUE_BADGE), fill=BOX_COLOUR)
            draw.text(
                (bx + ISSUE_BADGE / 2, by + ISSUE_BADGE / 2),
                str(n),
                fill=(255, 255, 255),
                font=font,
                anchor="mm",
            )
        return _png(crop)

    # --- the page view (read-only) ---------------------------------------------------

    def _record_pages(self, record_id: str) -> tuple[Any, list[int]]:
        rec = self.store.by_id().get(record_id)
        if rec is None:
            raise ReviewError("unknown record")
        pages = {*rec.record.pages, *(k.page for k in rec.observations)}
        return rec, sorted(pages)

    def _record_page(self, record_id: str, page_no: int) -> tuple[Any, list[int]]:
        rec, pages = self._record_pages(record_id)
        if page_no not in pages:
            raise ReviewError(f"no page {page_no} in this record")
        return rec, pages

    def records(self) -> list[dict[str, Any]]:
        """Every record with its pages, in the queue's record order."""
        with self._lock:
            flags = {rid: list(fs) for rid, fs in self.open_flags.items()}
        out = []
        for rec in sorted(
            self.store.records, key=lambda r: record_sort_key(r.record_id)
        ):
            _rec, pages = self._record_pages(rec.record_id)
            named = {
                k
                for f in flags.get(rec.record_id, ())
                if f.severity.value in ("error", "check")
                for k in f.keys
            }
            out.append(
                {
                    "record_id": rec.record_id,
                    "layout": rec.record.layout,
                    "pages": pages,
                    "flagged": len(named),
                }
            )
        return out

    def page_view(self, record_id: str, page_no: int) -> dict[str, Any]:
        """Every value read from one page with its box and how it stands now."""
        rec, pages = self._record_page(record_id, page_no)
        with self._lock:
            merged = merge_events(self.events)
            flags = list(self.open_flags.get(record_id, ()))
        resolved = resolve_records(
            self.store, merged, self.settings, bridge=None, record_ids=[record_id]
        )
        return build_page_view(
            rec,
            page_no,
            pages,
            self._page_rows.get((rec.record.file_hash, page_no)),
            resolved.of_record(record_id),
            flags,
            merged,
            self.reviewer,
        )

    def page_image_png(self, record_id: str, page_no: int) -> bytes:
        """The whole page with nothing drawn on it; the screen lays the boxes over."""
        rec, _pages = self._record_page(record_id, page_no)
        img, _page = self._page_image(rec.record.file_hash, page_no)
        w, h = img.size
        if w > PAGE_IMAGE_WIDTH:
            img = img.resize((PAGE_IMAGE_WIDTH, int(h * PAGE_IMAGE_WIDTH / w)))
        return _png(img)

    # --- the session ----------------------------------------------------------------

    def close(self) -> dict[str, Any]:
        """Append the session row once; counts for the console."""
        with self._lock:
            if self._closed:
                return {"answers": self.answers}
            self._closed = True
        ended = now_iso()
        append_session(
            self.project_dir / REVIEW_DIR,
            self.reviewer,
            self.session_id,
            self.started,
            ended,
            self.answers,
        )
        return {"answers": self.answers, "started": self.started, "ended": ended}


def _browse_of(text: str) -> tuple[Parameter, ColumnRole] | None:
    """``parameter:role`` from the page's browse choice; empty means the queue."""
    if not text:
        return None
    parameter, _, role = text.partition(":")
    try:
        return Parameter(parameter), ColumnRole(role)
    except ValueError:
        raise ReviewError("no such value to browse") from None


def _badge_font() -> Any:
    try:
        return ImageFont.load_default(size=int(ISSUE_BADGE * 0.7))
    except TypeError:  # Pillow before 10.1 has only the small bitmap font
        return ImageFont.load_default()


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def page_html(name: str = "page.html") -> str:
    return resources.files(__package__).joinpath(name).read_text(encoding="utf-8")


# --- HTTP -----------------------------------------------------------------------------


def _handler_for(service: ReviewService, stop: Callable[[], None]) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version = "spirotrace"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:
            # request lines carry record ids: nothing is ever logged
            return None

        # -- helpers --

        def _host_ok(self) -> bool:
            # the old tool's rule: only a browser on this machine is answered
            host = self.headers.get("Host") or ""
            if host.startswith("["):
                name = host[: host.find("]") + 1]
            else:
                name = host.split(":", 1)[0]
            return name in ALLOWED_HOSTS

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            self._send(
                status,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _query(self) -> dict[str, str]:
            q = parse_qs(urlsplit(self.path).query)
            return {k: v[-1] for k, v in q.items()}

        # -- routes --

        def do_GET(self) -> None:
            if not self._host_ok():
                self._json(HTTPStatus.FORBIDDEN, {"error": "local requests only"})
                return
            route = urlsplit(self.path).path
            q = self._query()
            try:
                if route == "/":
                    self._send(
                        HTTPStatus.OK,
                        page_html().encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                elif route == "/items":
                    self._json(
                        HTTPStatus.OK,
                        {
                            "items": service.items(
                                show_answered=q.get("answered") == "1",
                                still_error=q.get("still") == "1",
                                browse=_browse_of(q.get("browse", "")),
                            )
                        },
                    )
                elif route == "/issues":
                    self._json(
                        HTTPStatus.OK,
                        service.issues(browse=_browse_of(q.get("browse", ""))),
                    )
                elif route == "/issue":
                    one = service.issue(q.get("record", ""), q.get("id", ""))
                    self._json(HTTPStatus.OK, {"issue": one})
                elif route == "/cells":
                    listed = service.cells(q.get("record", ""))
                    self._json(HTTPStatus.OK, {"cells": listed})
                elif route == "/issueimage":
                    try:
                        page_no = int(q.get("page", ""))
                    except ValueError:
                        raise ReviewError("the page must be a number") from None
                    png = service.issue_png(
                        q.get("record", ""), q.get("id", ""), page_no
                    )
                    self._send(HTTPStatus.OK, png, "image/png")
                elif route == "/classic":
                    self._send(
                        HTTPStatus.OK,
                        page_html("classic.html").encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                elif route == "/values":
                    self._json(HTTPStatus.OK, {"values": service.values()})
                elif route == "/item":
                    one = service.item(q.get("record", ""), q.get("key", ""))
                    self._json(HTTPStatus.OK, {"item": one})
                elif route == "/status":
                    self._json(HTTPStatus.OK, service.status())
                elif route == "/view":
                    self._send(
                        HTTPStatus.OK,
                        page_html("view.html").encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                elif route == "/records":
                    self._json(HTTPStatus.OK, {"records": service.records()})
                elif route in ("/pageview", "/pageimage"):
                    record = q.get("record", "")
                    try:
                        page_no = int(q.get("page", ""))
                    except ValueError:
                        raise ReviewError("the page must be a number") from None
                    if route == "/pageview":
                        self._json(HTTPStatus.OK, service.page_view(record, page_no))
                    else:
                        png = service.page_image_png(record, page_no)
                        self._send(HTTPStatus.OK, png, "image/png")
                elif route in ("/snippet", "/page"):
                    make = (
                        service.snippet_png if route == "/snippet" else service.page_png
                    )
                    png = make(q.get("record", ""), q.get("key", ""))
                    self._send(HTTPStatus.OK, png, "image/png")
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "no such page"})
            except (ReviewError, AnswerError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_POST(self) -> None:
            if not self._host_ok():
                self._json(HTTPStatus.FORBIDDEN, {"error": "local requests only"})
                return
            route = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(payload, dict):
                    raise ReviewError("the body must be a JSON object")
                if route == "/answer":
                    self._json(HTTPStatus.OK, service.answer(payload))
                elif route == "/answers":
                    self._json(HTTPStatus.OK, service.answer_many(payload))
                elif route == "/seen":
                    self._json(HTTPStatus.OK, service.mark_seen(payload))
                elif route == "/quit":
                    self._json(HTTPStatus.OK, {"ok": True})
                    threading.Thread(target=stop, daemon=True).start()
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "no such action"})
            except (ReviewError, AnswerError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except (ValueError, UnicodeDecodeError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": f"bad request: {exc}"})

    return Handler


class ReviewServer:
    """The HTTP server around a :class:`ReviewService`; ``serve`` blocks."""

    def __init__(self, service: ReviewService, port: int = 0) -> None:
        self.service = service
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", port), _handler_for(service, self.stop)
        )
        self.httpd.daemon_threads = True

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def stop(self) -> None:
        self.httpd.shutdown()

    def serve(self, *, open_browser: bool = True) -> dict[str, Any]:
        """Serve until stopped (the page's Finish button or Ctrl+C); the session
        row is written on the way out."""
        if open_browser:
            webbrowser.open(self.url)
        try:
            self.httpd.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.httpd.server_close()
        return self.service.close()


def serve_review(
    project_dir: Path,
    settings: Settings,
    store: RawStore,
    reviewer: str,
    *,
    port: int = 0,
    open_browser: bool = True,
    core_fields: Iterable[CoreField] = (),
    core_only: bool = False,
    bridge: RspiroBridge | None = None,
    console: Console | None = None,
) -> dict[str, Any]:
    """``spirotrace review``: build the service, print counts, serve, close."""
    say = console or (lambda _m: None)
    service = ReviewService(
        project_dir,
        settings,
        store,
        reviewer,
        bridge=bridge,
        core_fields=tuple(core_fields),
        core_only=core_only,
        notice=say,
    )
    server = ReviewServer(service, port)
    c = service.counts()
    groups = group_counts(service.issue_list())
    say(
        f"worklist: {sum(g['issues'] for g in groups)} issues "
        f"({sum(g['open'] for g in groups)} open for this reviewer) "
        f"over {c['records']} records"
    )
    say(f"review app: {server.url} (Finish in the page, or Ctrl+C, ends the session)")
    result = server.serve(open_browser=open_browser)
    say(f"session ended: {result['answers']} answers")
    return result


def summary_of(sessions: Sequence[dict[str, str]]) -> dict[str, int]:
    """Counts for the console from session rows (never initials)."""
    return {
        "sessions": len(sessions),
        "answers": sum(int(r.get("answers") or 0) for r in sessions),
    }
