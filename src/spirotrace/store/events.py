"""Review events (checkpoint 3): one append-only file per reviewer.

An event is one reviewer's answer on one observation key. Files are only ever
appended to, under a lock held for the append (``msvcrt.locking`` on Windows,
``fcntl.flock`` elsewhere); nothing edits a file of values in place. Session
rows record wall-clock start and end per review session, which the review-
minutes figure uses. A third file per reviewer, ``seen_<initials>.csv``, holds
the record problems the reviewer marked as seen: problems that name no value,
so there is nothing to answer and no event to write (14 December 2026).
"""

from __future__ import annotations

import csv
import io
import os
import re
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, ClassVar

from .csvio import Notice, Row, StoreError, read_rows

EVENT_SCHEMA_VERSION = 1
EVENT_FILE_RE = re.compile(r"^events_([A-Za-z0-9]{1,8})\.csv$")
SESSION_FILE_RE = re.compile(r"^sessions_([A-Za-z0-9]{1,8})\.csv$")
SEEN_FILE_RE = re.compile(r"^seen_([A-Za-z0-9]{1,8})\.csv$")
REVIEWER_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")

ACTIONS: tuple[str, ...] = (
    "typed",
    "as_read",
    "not_readable",
    "empty",
    "dash",
    "struck",
    "exclude",
    "withdraw",
)
"""The eight actions approved at G2."""


def _no_notice(_: str) -> None:
    return None


@dataclass(frozen=True, slots=True)
class Event:
    """One reviewer answer; the columns of ``events_<initials>.csv``."""

    event_id: str
    sequence: int
    time: str
    reviewer: str
    record_id: str
    key: str
    action: str
    value: str = ""
    before_raw: str = ""
    before_value: str = ""
    note: str = ""
    open_rules: str = ""
    shown_at: str = ""
    elapsed_ms: int | None = None
    source: str = "app"
    source_fingerprint: str = ""
    tool_version: str = ""
    template_id: str = ""
    template_version: str = ""
    schema_version: int = EVENT_SCHEMA_VERSION

    COLUMNS: ClassVar[tuple[str, ...]] = (
        "schema_version",
        "event_id",
        "sequence",
        "time",
        "reviewer",
        "record_id",
        "key",
        "action",
        "value",
        "before_raw",
        "before_value",
        "note",
        "open_rules",
        "shown_at",
        "elapsed_ms",
        "source",
        "source_fingerprint",
        "tool_version",
        "template_id",
        "template_version",
    )

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise StoreError(f"unknown event action {self.action!r}")
        if not REVIEWER_RE.match(self.reviewer):
            raise StoreError("reviewer must be 1 to 8 letters or digits")
        if self.action == "exclude" and not self.note.strip():
            raise StoreError("an exclude event needs a note")
        if self.sequence < 1:
            raise StoreError("sequence starts at 1")

    def to_row(self) -> Row:
        return {
            "schema_version": str(self.schema_version),
            "event_id": self.event_id,
            "sequence": str(self.sequence),
            "time": self.time,
            "reviewer": self.reviewer,
            "record_id": self.record_id,
            "key": self.key,
            "action": self.action,
            "value": self.value,
            "before_raw": self.before_raw,
            "before_value": self.before_value,
            "note": self.note,
            "open_rules": self.open_rules,
            "shown_at": self.shown_at,
            "elapsed_ms": "" if self.elapsed_ms is None else str(self.elapsed_ms),
            "source": self.source,
            "source_fingerprint": self.source_fingerprint,
            "tool_version": self.tool_version,
            "template_id": self.template_id,
            "template_version": self.template_version,
        }

    @classmethod
    def from_row(cls, r: Mapping[str, str]) -> Event:
        version = int(r["schema_version"])
        if version > EVENT_SCHEMA_VERSION:
            raise StoreError(f"event schema version {version} is newer than this code")
        return cls(
            event_id=r["event_id"],
            sequence=int(r["sequence"]),
            time=r["time"],
            reviewer=r["reviewer"],
            record_id=r["record_id"],
            key=r["key"],
            action=r["action"],
            value=r["value"],
            before_raw=r["before_raw"],
            before_value=r["before_value"],
            note=r["note"],
            open_rules=r["open_rules"],
            shown_at=r["shown_at"],
            elapsed_ms=int(r["elapsed_ms"]) if r["elapsed_ms"] else None,
            source=r["source"],
            source_fingerprint=r["source_fingerprint"],
            tool_version=r["tool_version"],
            template_id=r["template_id"],
            template_version=r["template_version"],
            schema_version=version,
        )


def new_event_id() -> str:
    return uuid.uuid4().hex


def reviewer_as_written(review_dir: Path, reviewer: str) -> str:
    """``reviewer`` in the case an earlier session wrote it in, if there was one.

    File names ignore case on Windows and the network drive: ``kh`` would append
    to ``events_KH.csv``, and a file holding two spellings is refused on read.
    """
    if not review_dir.is_dir():
        return reviewer
    for path in sorted(review_dir.iterdir()):
        m = (
            EVENT_FILE_RE.match(path.name)
            or SESSION_FILE_RE.match(path.name)
            or SEEN_FILE_RE.match(path.name)
        )
        if m is not None and m.group(1).lower() == reviewer.lower():
            return m.group(1)
    return reviewer


def events_path(review_dir: Path, reviewer: str) -> Path:
    return review_dir / f"events_{reviewer}.csv"


def sessions_path(review_dir: Path, reviewer: str) -> Path:
    return review_dir / f"sessions_{reviewer}.csv"


@contextmanager
def _locked(f: IO[bytes]) -> Iterator[None]:
    """Hold an exclusive lock on the open file for the duration."""
    if sys.platform == "win32":
        import msvcrt

        f.seek(0, os.SEEK_END)
        pos = f.tell()
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        try:
            f.seek(pos)
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _append_rows(path: Path, columns: tuple[str, ...], rows: Sequence[Row]) -> None:
    """Append the rows in one write under the lock: all of them or none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = io.StringIO()
    w = csv.DictWriter(text, fieldnames=list(columns), lineterminator="\n")
    with path.open("a+b") as f, _locked(f):
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            w.writeheader()
        for row in rows:
            w.writerow({c: row.get(c, "") for c in columns})
        f.write(text.getvalue().encode("utf-8"))
        f.flush()


def _append_row(path: Path, columns: tuple[str, ...], row: Row) -> None:
    _append_rows(path, columns, [row])


def next_sequence(review_dir: Path, reviewer: str) -> int:
    path = events_path(review_dir, reviewer)
    if not path.is_file():
        return 1
    rows = read_rows(path, Event.COLUMNS)
    return 1 + max((int(r["sequence"]) for r in rows), default=0)


def append_event(review_dir: Path, event: Event) -> None:
    """Append one event to the reviewer's file (header written on first use)."""
    _append_row(events_path(review_dir, event.reviewer), Event.COLUMNS, event.to_row())


def append_events(review_dir: Path, events: Sequence[Event]) -> None:
    """Append one reviewer's events in a single write.

    Answers saved together belong together: a write that fails leaves none of
    them on file, not the first few.
    """
    if not events:
        return
    if len({e.reviewer for e in events}) != 1:
        raise StoreError("events appended together must be one reviewer's")
    _append_rows(
        events_path(review_dir, events[0].reviewer),
        Event.COLUMNS,
        [e.to_row() for e in events],
    )


SESSION_COLUMNS: tuple[str, ...] = (
    "session_id",
    "reviewer",
    "started",
    "ended",
    "answers",
)


def append_session(
    review_dir: Path,
    reviewer: str,
    session_id: str,
    started: str,
    ended: str,
    answers: int,
) -> None:
    if not REVIEWER_RE.match(reviewer):
        raise StoreError("reviewer must be 1 to 8 letters or digits")
    _append_row(
        sessions_path(review_dir, reviewer),
        SESSION_COLUMNS,
        {
            "session_id": session_id,
            "reviewer": reviewer,
            "started": started,
            "ended": ended,
            "answers": str(answers),
        },
    )


def read_events(review_dir: Path, notice: Notice = _no_notice) -> list[Event]:
    """Every event of every reviewer file in ``review_dir`` (missing folder: none)."""
    out: list[Event] = []
    if not review_dir.is_dir():
        return out
    for path in sorted(review_dir.iterdir()):
        m = EVENT_FILE_RE.match(path.name)
        if m is None:
            continue
        # A message here reaches the console, so it names the row and never the
        # cell: an answer is a value, and the file name holds the initials.
        rows = _rows_of(path, Event.COLUMNS, "an events file", notice)
        for n, r in enumerate(rows, 2):
            try:
                e = Event.from_row(r)
            except StoreError:
                raise  # the schema version is newer than this code: said as it is
            except ValueError as exc:
                raise StoreError(
                    f"an events file in review/: row {n} cannot be read "
                    f"({type(exc).__name__})"
                ) from None
            if e.reviewer != m.group(1):
                raise StoreError(
                    f"an events file in review/: row {n} is by another reviewer "
                    "than the file name says"
                )
            out.append(e)
    return out


def _rows_of(
    path: Path, columns: Sequence[str], what: str, notice: Notice
) -> list[Row]:
    def said(message: str) -> None:
        # read_rows names the file; here that would put initials on the console
        notice(f"{what} in review/{message.removeprefix(path.name)}")

    try:
        return read_rows(path, columns, said)
    except StoreError:
        raise StoreError(
            f"{what} in review/ cannot be read (a column is missing)"
        ) from None


def read_sessions(review_dir: Path, notice: Notice = _no_notice) -> list[Row]:
    out: list[Row] = []
    if not review_dir.is_dir():
        return out
    for path in sorted(review_dir.iterdir()):
        if SESSION_FILE_RE.match(path.name):
            out.extend(_rows_of(path, SESSION_COLUMNS, "a sessions file", notice))
    return out


SEEN_COLUMNS: tuple[str, ...] = (
    "time",
    "reviewer",
    "record_id",
    "issue_id",
    "flag_key",
    "rule_id",
    "session_id",
)


def seen_path(review_dir: Path, reviewer: str) -> Path:
    return review_dir / f"seen_{reviewer}.csv"


def append_seen(
    review_dir: Path,
    reviewer: str,
    record_id: str,
    issue_id: str,
    flag_key: str,
    rule_id: str,
    time: str,
    session_id: str = "",
) -> None:
    """Record that ``reviewer`` looked at a record problem that names no value.

    It changes no value and is no event: the flag stays as it is in every
    output, and only the review worklist reads this file.
    """
    if not REVIEWER_RE.match(reviewer):
        raise StoreError("reviewer must be 1 to 8 letters or digits")
    _append_row(
        seen_path(review_dir, reviewer),
        SEEN_COLUMNS,
        {
            "time": time,
            "reviewer": reviewer,
            "record_id": record_id,
            "issue_id": issue_id,
            "flag_key": flag_key,
            "rule_id": rule_id,
            "session_id": session_id,
        },
    )


def read_seen(review_dir: Path, notice: Notice = _no_notice) -> list[Row]:
    """Every seen mark of every reviewer (missing folder: none).

    A seen file that cannot be read (empty, or not in this format) is passed
    over with a notice: the marks only shorten the worklist, so losing them
    must not stop a review.
    """
    out: list[Row] = []
    if not review_dir.is_dir():
        return out
    for path in sorted(review_dir.iterdir()):
        if not SEEN_FILE_RE.match(path.name):
            continue
        try:
            out.extend(read_rows(path, SEEN_COLUMNS, notice))
        except StoreError:
            # the file name holds initials: the console is counts only
            notice("a seen-marks file could not be read; passed over")
    return out
