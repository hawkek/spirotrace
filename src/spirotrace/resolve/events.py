"""Merging review events (seam 4): latest wins within one reviewer only; a
disagreement between reviewers is listed, never settled silently.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from spirotrace.store import Event, RawStore


def rests_on_another_reading(event: Event, raw_text: str) -> bool:
    """True when ``event`` accepted a reading that is no longer the one stored.

    ``as_read``, ``exclude`` and a ``struck`` with no value say something about
    the value as it was read; a typed value stands by itself. The review app
    records the raw text the reviewer saw (``before_raw``): when a later run
    reads the place differently, the answer is about another reading.

    An event with no recorded text is applied as it is: it was not made in the
    app, or the place was blank when it was answered, and the two cannot be
    told apart.
    """
    if event.action == "struck":
        rests = not event.value.strip()
    else:
        rests = event.action in ("as_read", "exclude")
    return rests and bool(event.before_raw) and event.before_raw != raw_text


def live_events(
    events: Iterable[Event], store: RawStore
) -> tuple[list[Event], list[Event]]:
    """Split ``events`` into those that still apply and those set aside.

    An answer set aside is as if it had not been given: the value is open again
    in review and takes its status from the rules at export. The event stays in
    its file. An event on a key the store no longer holds is kept (an orphan).
    """
    raw = {k.to_string(): o.raw_text for k, o in store.observations().items()}
    live: list[Event] = []
    stale: list[Event] = []
    for e in events:
        gone = e.key in raw and rests_on_another_reading(e, raw[e.key])
        (stale if gone else live).append(e)
    return live, stale


def _order(e: Event) -> tuple[str, int]:
    return (e.time, e.sequence)


def _same_answer(a: Event, b: Event) -> bool:
    return a.action == b.action and a.value.strip() == b.value.strip()


@dataclass(slots=True)
class MergedEvents:
    """Each key's latest event per reviewer, and the keys the reviewers disagree on."""

    latest: dict[str, dict[str, Event]] = field(default_factory=dict)
    disagreements: dict[str, dict[str, Event]] = field(default_factory=dict)
    count: int = 0
    reviewers: frozenset[str] = frozenset()

    def settled(self, key: str) -> Event | None:
        """The one answer every reviewer with an event on ``key`` agrees on, else None."""
        if key in self.disagreements:
            return None
        by_reviewer = self.latest.get(key)
        if not by_reviewer:
            return None
        return max(by_reviewer.values(), key=_order)

    def reviewers_of(self, key: str) -> tuple[str, ...]:
        return tuple(sorted(self.latest.get(key, {})))


def merge_events(events: Iterable[Event]) -> MergedEvents:
    """Keep the latest event per (key, reviewer); a ``withdraw`` retracts that
    reviewer's answer on the key; list keys whose reviewers' answers differ."""
    latest: dict[str, dict[str, Event]] = defaultdict(dict)
    reviewers: set[str] = set()
    count = 0
    for e in sorted(events, key=lambda e: (e.reviewer, e.key, _order(e))):
        count += 1
        reviewers.add(e.reviewer)
        if e.action == "withdraw":
            latest[e.key].pop(e.reviewer, None)
        else:
            latest[e.key][e.reviewer] = e
    merged = MergedEvents(count=count, reviewers=frozenset(reviewers))
    for key, by_reviewer in latest.items():
        if not by_reviewer:
            continue
        merged.latest[key] = dict(by_reviewer)
        answers = list(by_reviewer.values())
        if any(not _same_answer(answers[0], a) for a in answers[1:]):
            merged.disagreements[key] = dict(by_reviewer)
    return merged
