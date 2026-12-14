"""The worklist: one issue per problem, in the order a reviewer works.

The flag queue lists cells; a reviewer works on problems. A ratio that does not
match its FEV1 and FVC is one problem with three values, and answering it one
value at a time is three visits. An issue is the problem: its message, every
value it involves, and whether this reviewer has dealt with it.

Four kinds of issue:

``flag``
    An open error or check flag (the raw run's and the rerun's, the post-derive
    rules' included). One that names no value is a record problem: there is
    nothing to answer, so it is marked as seen.
``missing``
    A value the reader stored as ``not_on_page`` that no open flag names: the
    place it left for something it did not find, to be typed in or confirmed
    absent.
``abnormal``
    A result outside its limit: the derived rows the export works out (below
    the lower limit of normal, a positive bronchodilator response), and DLCO
    and KCO below their limit, which have no derived row and are judged here
    by the rule those rows use. Not a suspected error: the values behind a
    finding that matters are confirmed against the page. It lists; it changes
    no value and raises no flag.
``browse``
    One value for every record, or one cell opened on its own.

Groups, in working order: 1 blank or missing (the dataset has no value until
it is answered), 2 numbers on the record disagree, 3 unusual values, 4 reading
checks, 5 abnormal results to confirm (last, because fixing a misread number
changes which results are abnormal).
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from spirotrace.checks import Flag, Severity
from spirotrace.checks.registry import RULES
from spirotrace.checks.thresholds import T
from spirotrace.derive import DerivedRow
from spirotrace.model import (
    ColumnRole,
    ObservationKey,
    Parameter,
    ValueState,
)
from spirotrace.resolve import MergedEvents, ResolvedValue
from spirotrace.store import RawStore, ReadRecord

from .queue import QUEUED_SEVERITIES, CoreField, record_sort_key

P, R = Parameter, ColumnRole

GROUPS: tuple[tuple[int, str], ...] = (
    (1, "Blank or missing"),
    (2, "Numbers disagree"),
    (3, "Unusual value"),
    (4, "Reading check"),
    (5, "Abnormal, confirm"),
)
GROUP_HINTS: dict[int, str] = {
    1: "Errors, whose values stay blank in the dataset until you answer, "
    "and values the reader did not find on the page.",
    2: "Values that do not agree with each other, with a recalculation, "
    "or with what the report's text says.",
    3: "Values outside the usual range or far from the rest of the cohort.",
    4: "Smaller reading and layout checks: likely fine, worth a look.",
    5: "Results below the lower limit or a positive bronchodilator response: "
    "not suspected errors, confirm the values were read right.",
}

# A rule's layer says what kind of work its flag is. An error is group 1
# whatever its layer: the value is blank in the dataset until it is answered.
# The derived layer's one check ("pattern not computed") follows from other open
# problems and clears with them, so it waits with the reading checks.
_DISAGREE_LAYERS = frozenset({"consistency", "gli", "free_text"})
_UNUSUAL_LAYERS = frozenset({"range", "cohort"})

_PER_TEST_INTERPRETATIONS = frozenset(
    {
        P.INTERPRETATION_SPIROMETRY,
        P.INTERPRETATION_VOLUMES,
        P.INTERPRETATION_GAS_TRANSFER,
    }
)


@dataclass(frozen=True, slots=True)
class Abnormal:
    """One abnormal result of a record and the values it rests on."""

    name: str
    title: str
    detail: str
    keys: tuple[ObservationKey, ...]


@dataclass(frozen=True, slots=True)
class Issue:
    """One problem for the reviewer; ``keys`` are the values it involves."""

    id: str
    kind: str
    group: int
    record_id: str
    title: str
    why: str
    keys: tuple[ObservationKey, ...]
    page: int | None
    done: bool
    rule_id: str = ""
    severity: str = ""
    core: bool = False
    flag_key: str = ""
    still_flagged: bool = False
    """The flag still fires after the answers (a done issue may be either)."""

    @property
    def needs_seen(self) -> bool:
        """A record problem: no value to answer, so it is marked as seen."""
        return self.kind == "flag" and not self.keys

    def sort_key(self) -> tuple[Any, ...]:
        return (
            self.group,
            0 if self.core else 1,
            record_sort_key(self.record_id),
            self.page or 0,
            self.title,
            self.id,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "group": self.group,
            "record_id": self.record_id,
            "title": self.title,
            "why": self.why,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "page": self.page,
            "pages": sorted({k.page for k in self.keys})
            or ([] if self.page is None else [self.page]),
            "keys": [k.to_string() for k in self.keys],
            "n_values": len(self.keys),
            "done": self.done,
            "still_flagged": self.still_flagged,
            "needs_seen": self.needs_seen,
            "core": self.core,
        }


def cell_name(key: ObservationKey) -> str:
    """A value's name as the review screen shows it."""
    name = f"{key.parameter.value} · {key.column_role.value}"
    return name if key.display_position == 1 else f"{name} {key.display_position}"


def group_of(flag: Flag, rec: ReadRecord) -> int:
    """The working group of a flag (see the module docstring)."""
    missing = any(
        rec.observations[k].value_state is ValueState.NOT_ON_PAGE
        for k in flag.keys
        if k in rec.observations
    )
    if missing or flag.severity is Severity.ERROR:
        return 1
    if flag.layer in _DISAGREE_LAYERS:
        return 2
    if flag.layer in _UNUSUAL_LAYERS:
        return 3
    return 4


# --- abnormal results ---------------------------------------------------------

# Derived rows that state a result below its lower limit, and where its value,
# limit and z sit: the three numbers to confirm.
_BELOW_ROWS: tuple[tuple[str, str, Parameter, ColumnRole], ...] = (
    ("ratio_below_lln", "FEV1/FVC below the lower limit", P.FEV1_FVC, R.PRE),
    ("fvc_below_lln", "FVC below the lower limit", P.FVC, R.PRE),
    ("fev1_below_lln", "FEV1 below the lower limit", P.FEV1, R.PRE),
    ("tlc_below_lln", "TLC below the lower limit", P.TLC, R.MEASURED),
)
# Results the export derives no row for, judged by the rule it uses for the
# rows above (the z-score when usable, else the value against the printed
# limit). They are listed for confirmation only.
_BELOW_EXTRA: tuple[tuple[str, Parameter], ...] = (
    ("DLCO below the lower limit", P.DLCO),
    ("KCO below the lower limit", P.KCO),
)


def _slot(
    values: Mapping[ObservationKey, ResolvedValue], p: Parameter, r: ColumnRole
) -> ResolvedValue | None:
    """The record's value of (parameter, role) at position 1, lowest page first."""
    found = [
        v
        for k, v in values.items()
        if k.parameter is p and k.column_role is r and k.display_position == 1
    ]
    return min(found, key=lambda v: v.key.page) if found else None


def _number(v: ResolvedValue | None) -> float | None:
    if v is None or not v.usable:
        return None
    return v.resolved.parsed_value


def _trio(
    values: Mapping[ObservationKey, ResolvedValue],
    p: Parameter,
    vrole: ColumnRole,
    limit: ColumnRole,
) -> tuple[ObservationKey, ...]:
    found = (_slot(values, p, r) for r in (vrole, limit, R.Z))
    return tuple(v.key for v in found if v is not None)


def _below(values: Mapping[ObservationKey, ResolvedValue], p: Parameter) -> bool:
    """Below the lower limit, by the rule derive uses for its ``_below_lln``
    rows: the printed z against the same threshold when it is usable, otherwise
    the measured value against the printed limit."""
    z = _number(_slot(values, p, R.Z))
    if z is not None:
        return z < T("z_lln")
    v, lim = _number(_slot(values, p, R.MEASURED)), _number(_slot(values, p, R.LLN))
    return v is not None and lim is not None and v < lim


def abnormal_results(
    rows: Mapping[str, DerivedRow], values: Mapping[ObservationKey, ResolvedValue]
) -> list[Abnormal]:
    """A record's abnormal results, from its derived rows and resolved values."""
    out: list[Abnormal] = []
    for name, title, p, vrole in _BELOW_ROWS:
        row = rows.get(name)
        if row is None or row.value != "yes":
            continue
        keys = dict.fromkeys((*_trio(values, p, vrole, R.LLN), *row.inputs))
        out.append(Abnormal(name, title, f"judged by {row.basis}", tuple(keys)))
    row = rows.get("bdr_positive_2022")
    if row is not None and row.value == "yes":
        out.append(
            Abnormal(
                "bdr_positive_2022",
                "Positive bronchodilator response",
                row.basis,
                tuple(row.inputs),
            )
        )
    for title, p in _BELOW_EXTRA:
        if _below(values, p):
            name = f"below_lln_{p.value}"
            keys_ = _trio(values, p, R.MEASURED, R.LLN)
            out.append(Abnormal(name, title, "", keys_))
    return [a for a in out if a.keys]


# --- the list -----------------------------------------------------------------


def issue_id(kind: str, *parts: object) -> str:
    """A short id that is the same in every session: the kind's letter and a
    hash of what identifies the issue."""
    text = "\x1f".join(str(p) for p in parts)
    return f"{kind[0]}-{hashlib.sha1(text.encode('utf-8')).hexdigest()[:16]}"


def _flag_identity(f: Flag) -> tuple[object, ...]:
    """What tells one flag of a record from another. A flag that names values
    is its rule and those values; one that names none (several of one rule may
    stand on a record: two tables not found) is also its page and message."""
    return (f.flag_key,) if f.keys else (f.flag_key, f.page, f.message)


def _answered(merged: MergedEvents, reviewer: str, key: ObservationKey) -> bool:
    return reviewer in merged.latest.get(key.to_string(), {})


def build_issues(
    store: RawStore,
    open_flags: Mapping[str, Sequence[Flag]],
    merged: MergedEvents,
    reviewer: str,
    core_fields: Iterable[CoreField] = (),
    *,
    seen: Collection[str] = (),
    abnormal: Mapping[str, Sequence[Abnormal]] | None = None,
    core_only: bool = False,
) -> list[Issue]:
    """Every issue, in working order.

    ``open_flags`` holds each record's flags still open after the answers
    (derived ones included). A raw-run flag no longer among them is listed as
    done: the answers settled it. ``seen`` holds the ids of the record problems
    this reviewer marked as seen.
    """
    core = frozenset(core_fields)
    raw: dict[str, list[Flag]] = {}
    for f in store.flags:
        if f.severity in QUEUED_SEVERITIES:
            raw.setdefault(f.record_id, []).append(f)
    issues: list[Issue] = []
    for rec in store.records:
        rid = rec.record_id
        current: dict[str, Flag] = {}
        for f in open_flags.get(rid, ()):
            if f.severity in QUEUED_SEVERITIES:
                current.setdefault(issue_id("flag", *_flag_identity(f)), f)
        flags = dict(current)
        for f in raw.get(rid, ()):
            flags.setdefault(issue_id("flag", *_flag_identity(f)), f)
        # a value named by a flag still open is offered there; one whose flag
        # has cleared without it being answered gets an issue of its own below
        flagged: set[ObservationKey] = set()
        for iid, f in flags.items():
            keys = tuple(k for k in f.keys if k in rec.observations)
            if iid in current:
                flagged.update(keys)
            if keys:
                done = iid not in current or all(
                    _answered(merged, reviewer, k) for k in keys
                )
            else:
                done = iid not in current or iid in seen
            issues.append(
                Issue(
                    id=iid,
                    kind="flag",
                    group=group_of(f, rec),
                    record_id=rid,
                    # the message says what is wrong on this record; the rule's
                    # own line says why that is a problem
                    title=(f"{cell_name(keys[0])}: " if len(keys) == 1 else "")
                    + f.message,
                    why=RULES[f.rule_id].why if f.rule_id in RULES else "",
                    keys=keys,
                    page=f.page if f.page is not None else _first_page(rec),
                    done=done,
                    rule_id=f.rule_id,
                    severity=f.severity.value,
                    core=any((k.parameter, k.column_role) in core for k in keys),
                    flag_key=f.flag_key,
                    still_flagged=iid in current,
                )
            )
        has_finding_place = any(
            k.parameter in _PER_TEST_INTERPRETATIONS for k in rec.observations
        )
        for key, obs in rec.observations.items():
            if obs.value_state is not ValueState.NOT_ON_PAGE or key in flagged:
                continue
            if key.parameter is P.INTERPRETATION_PATTERN and has_finding_place:
                # the stated pattern is worked out from the per-test findings
                # when no pattern phrase is printed: their places cover it
                continue
            issues.append(
                Issue(
                    id=issue_id("missing", rid, key.to_string()),
                    kind="missing",
                    group=1,
                    record_id=rid,
                    title="Not found by the reader",
                    why=(
                        f"{cell_name(key)} was not found on the page. Type what "
                        "the page says, or = if it is not there."
                    ),
                    keys=(key,),
                    page=key.page,
                    done=_answered(merged, reviewer, key),
                    core=(key.parameter, key.column_role) in core,
                )
            )
        for a in (abnormal or {}).get(rid, ()):
            keys = tuple(k for k in a.keys if k in rec.observations)
            if not keys:
                continue
            issues.append(
                Issue(
                    id=issue_id("abnormal", rid, a.name),
                    kind="abnormal",
                    group=5,
                    record_id=rid,
                    title=a.title,
                    why=(
                        "Not a suspected error: confirm the values behind this "
                        "result were read right."
                        + (f" ({a.detail})" if a.detail else "")
                    ),
                    keys=keys,
                    page=keys[0].page,
                    done=all(_answered(merged, reviewer, k) for k in keys),
                    core=any((k.parameter, k.column_role) in core for k in keys),
                )
            )
    if core_only:
        issues = [i for i in issues if i.core]
    issues.sort(key=Issue.sort_key)
    return issues


def _first_page(rec: ReadRecord) -> int | None:
    pages = [*rec.record.pages, *(k.page for k in rec.observations)]
    return min(pages) if pages else None


def group_counts(issues: Iterable[Issue]) -> list[dict[str, Any]]:
    """Each group with its issues and how many are still open."""
    listed = list(issues)
    return [
        {
            "id": gid,
            "name": name,
            "hint": GROUP_HINTS[gid],
            "issues": sum(1 for i in listed if i.group == gid),
            "open": sum(1 for i in listed if i.group == gid and not i.done),
        }
        for gid, name in GROUPS
    ]
