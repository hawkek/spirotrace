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
"""

from __future__ import annotations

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

from PIL import Image, ImageDraw

from spirotrace import __version__
from spirotrace.checks import Flag
from spirotrace.config import Settings
from spirotrace.ingest import render_page
from spirotrace.ingest.second_ocr import crop_box
from spirotrace.model import (
    ColumnRole,
    ModelError,
    ObservationKey,
    Page,
    Parameter,
)
from spirotrace.resolve import apply_event, merge_events, resolve_records
from spirotrace.rspiro import RspiroBridge
from spirotrace.store import (
    Event,
    RawStore,
    append_event,
    append_session,
    new_event_id,
    next_sequence,
    now_iso,
    read_events,
    reviewer_as_written,
)

from .answers import AnswerError, parse_answer
from .pageview import build_page_view
from .queue import (
    CoreField,
    QueueItem,
    box_source,
    build_queue,
    is_gli_input,
    raw_open_flags,
    record_sort_key,
    shown_value,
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
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: str = field(default_factory=now_iso)
    answers: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _render_lock: threading.Lock = field(default_factory=threading.Lock)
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
        self.events = read_events(self.project_dir / REVIEW_DIR)
        merged = merge_events(self.events)
        if merged.count == 0:
            self.open_flags = raw_open_flags(self.store)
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
            if self.bridge is None or resolved.check.rules_not_run:
                # no R, or R failed: the gli flags were not rerun, so the raw
                # run's stand (a failed run must not read as flags cleared)
                raw = raw_open_flags(self.store)
                for rid, flags in self.open_flags.items():
                    flags.extend(f for f in raw.get(rid, ()) if f.layer == "gli")
                if self.bridge is not None:
                    say(
                        f"rspiro did not run ({resolved.check.not_run_reason}): "
                        "gli flags kept as run"
                    )
        # review time starts when the queue is ready, not while R recalculates
        self.started = now_iso()

    # --- the queue ------------------------------------------------------------------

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
        record_id = str(payload.get("record_id", ""))
        key_string = str(payload.get("key", ""))
        text = str(payload.get("answer", ""))
        shown_at = str(payload.get("shown_at", ""))
        elapsed = payload.get("elapsed_ms")
        elapsed_ms = int(elapsed) if isinstance(elapsed, (int, float)) else None
        rec, key = self._lookup(record_id, key_string)
        obs = rec.observations[key]
        with self._lock:
            if key_string in self._in_flight:
                raise ReviewError("that cell is being saved; wait a moment")
            self._in_flight.add(key_string)
        try:
            merged = merge_events(self.events)
            mine = merged.latest.get(key_string, {}).get(self.reviewer)
            answer = parse_answer(text, key, has_own_answer=mine is not None)
            open_rules = " ".join(
                sorted(
                    {
                        f.rule_id
                        for f in self.open_flags.get(record_id, ())
                        if key in f.keys
                    }
                )
            )
            review_dir = self.project_dir / REVIEW_DIR
            event = Event(
                new_event_id(),
                next_sequence(review_dir, self.reviewer),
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
                elapsed_ms=elapsed_ms,
                source="app",
                tool_version=__version__,
                template_id=key.template_id,
                template_version=str(obs.template_version),
            )
            if answer.action != "withdraw":
                # the events file is append-only: an answer the model refuses must
                # not reach it, or every later export fails on that row
                try:
                    apply_event(obs, event)
                except ValueError as exc:
                    raise ReviewError(
                        "that answer cannot be applied to this cell; nothing saved"
                    ) from exc
            append_event(review_dir, event)
            with self._lock:
                self.events.append(event)
                self.answers += 1
            self._rerun(record_id, key)
        finally:
            with self._lock:
                self._in_flight.discard(key_string)
        return {"ok": True, "action": answer.action, **self.counts()}

    def _rerun(self, record_id: str, key: ObservationKey) -> None:
        """The record's rules over its resolved values; layers not rerun are kept."""
        bridge = self.bridge if is_gli_input(key) else None
        with self._lock:
            merged = merge_events(self.events)
            previous = list(self.open_flags.get(record_id, ()))
        resolved = resolve_records(
            self.store, merged, self.settings, bridge=bridge, record_ids=[record_id]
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
    say(
        f"queue: {c['items']} items ({c['open']} open for this reviewer, "
        f"{c['core']} core) over {c['records']} records"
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
