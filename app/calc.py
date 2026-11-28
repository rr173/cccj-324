"""Pure(ish) computation over the evidence tables.

Key rules implemented here
--------------------------
* An order needs both roles present; a worker is *present for a role* only on
  ``order_interval ∩ current_assignment_interval ∩ current_attendance_interval``.
* Paid minutes are the integer minutes where the worker's own presence for a
  role overlaps at least one presence of the other role.
* Uncovered minutes are reported as ``pending_explanation``; no minutes are
  ever derived from the plan (assignment alone) without attendance.
* A worker must never be paid for the same minute twice.  Overlaps between a
  worker's paid sources across orders (or across roles) are reported and block
  settlement -- no source is silently picked by insertion order.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass

from .errors import ConflictError, NotFound
from .timeutil import from_minute, intersect, normalise

ROLES = ("primary", "review")
OTHER_ROLE = {"primary": "review", "review": "primary"}


@dataclass(frozen=True)
class Presence:
    order_id: int
    role: str
    worker_id: int
    assignment_id: int
    assignment_version_id: int
    attendance_version_id: int
    start: int
    end: int


@dataclass(frozen=True)
class Source:
    order_id: int
    role: str
    worker_id: int
    worker_name: str
    assignment_id: int
    assignment_version_id: int
    attendance_version_id: int
    start: int
    end: int
    price_cents: int

    @property
    def minutes(self) -> int:
        return self.end - self.start

    @property
    def amount_cents(self) -> int:
        return self.minutes * self.price_cents

    def key(self):
        return (
            self.order_id,
            self.role,
            self.worker_id,
            self.assignment_id,
            self.assignment_version_id,
            self.attendance_version_id,
            self.price_cents,
        )


# ---------------------------------------------------------------------------
# loading


def get_worker(conn: sqlite3.Connection, worker_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM workers WHERE id = ?", (worker_id,)).fetchone()
    if row is None:
        raise NotFound(f"工人 {worker_id} 不存在", details={"worker_id": worker_id})
    return row


def get_order(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise NotFound(f"订单 {order_id} 不存在", details={"order_id": order_id})
    return row


def get_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM pay_periods WHERE id = ?", (period_id,)).fetchone()
    if row is None:
        raise NotFound(f"账期 {period_id} 不存在", details={"period_id": period_id})
    return row


def get_settlement(conn: sqlite3.Connection, settlement_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM settlements WHERE id = ?", (settlement_id,)
    ).fetchone()
    if row is None:
        raise NotFound(
            f"结算 {settlement_id} 不存在", details={"settlement_id": settlement_id}
        )
    return row


def load_presences(
    conn: sqlite3.Connection, order: sqlite3.Row
) -> tuple[dict[str, list[Presence]], list[dict]]:
    """Current (role -> presences) for an order, plus open-report notes."""
    presences: dict[str, list[Presence]] = {role: [] for role in ROLES}
    open_reports: list[dict] = []

    assignment_versions = conn.execute(
        """
        SELECT av.*, a.order_id
        FROM assignment_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE a.order_id = ? AND av.superseded_by IS NULL
        ORDER BY av.start_min, av.id
        """,
        (order["id"],),
    ).fetchall()

    for av in assignment_versions:
        attendance = conn.execute(
            """
            SELECT * FROM attendance_versions
            WHERE assignment_id = ? AND worker_id = ? AND superseded_by IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            (av["assignment_id"], av["worker_id"]),
        ).fetchone()
        if attendance is None:
            continue
        if attendance["check_out_min"] is None:
            open_reports.append(
                {
                    "order_id": order["id"],
                    "role": av["role"],
                    "worker_id": av["worker_id"],
                    "assignment_id": av["assignment_id"],
                    "assignment_version_id": av["id"],
                    "attendance_version_id": attendance["id"],
                    "check_in": from_minute(attendance["check_in_min"]),
                    "check_in_min": attendance["check_in_min"],
                    "reason": "attendance_open",
                    "affects_order": attendance["check_in_min"] < order["end_min"],
                    "message": "报到尚未离开，离开前不计酬",
                }
            )
            continue

        start = max(
            order["start_min"], av["start_min"], attendance["check_in_min"]
        )
        end = min(order["end_min"], av["end_min"], attendance["check_out_min"])
        if start < end:
            presences[av["role"]].append(
                Presence(
                    order_id=order["id"],
                    role=av["role"],
                    worker_id=av["worker_id"],
                    assignment_id=av["assignment_id"],
                    assignment_version_id=av["id"],
                    attendance_version_id=attendance["id"],
                    start=start,
                    end=end,
                )
            )
    return presences, open_reports


def assert_role_disjoint(order_id: int, presences: dict[str, list[Presence]]) -> None:
    """Defensive check: dispatch must be non-overlapping per order+role."""
    for role, items in presences.items():
        ordered = sorted(items, key=lambda p: (p.start, p.end))
        for previous, current in zip(ordered, ordered[1:]):
            if current.start < previous.end:
                raise ConflictError(
                    "同一订单同一岗位存在重叠派工/报到证据，无法唯一确定计酬来源",
                    details={
                        "code": "role_schedule_overlap",
                        "order_id": order_id,
                        "role": role,
                        "overlap": {
                            "start": from_minute(current.start),
                            "end": from_minute(min(previous.end, current.end)),
                            "assignment_ids": [
                                previous.assignment_id,
                                current.assignment_id,
                            ],
                        },
                    },
                )


# ---------------------------------------------------------------------------
# order timeline (display: effective / pending explanation / conflict)


def _presence_dict(p: Presence) -> dict:
    return {
        "worker_id": p.worker_id,
        "role": p.role,
        "assignment_id": p.assignment_id,
        "assignment_version_id": p.assignment_version_id,
        "attendance_version_id": p.attendance_version_id,
        "start": from_minute(p.start),
        "end": from_minute(p.end),
        "start_min": p.start,
        "end_min": p.end,
    }


def _merge_segments(segments: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for seg in segments:
        if merged:
            last = merged[-1]
            same_signature = (
                last["status"] == seg["status"]
                and last["missing_roles"] == seg["missing_roles"]
                and last["conflict"] == seg["conflict"]
                and (last["primary"] or {}).get("assignment_version_id")
                == (seg["primary"] or {}).get("assignment_version_id")
                and (last["review"] or {}).get("assignment_version_id")
                == (seg["review"] or {}).get("assignment_version_id")
                and last["end_min"] == seg["start_min"]
            )
            if same_signature:
                last["end_min"] = seg["end_min"]
                last["end"] = seg["end"]
                last["minutes"] += seg["minutes"]
                last["primary_amount_cents"] += seg["primary_amount_cents"]
                last["review_amount_cents"] += seg["review_amount_cents"]
                continue
        merged.append(seg)
    return merged


def order_timeline(conn: sqlite3.Connection, order: sqlite3.Row) -> dict:
    presences, open_reports = load_presences(conn, order)
    assert_role_disjoint(order["id"], presences)

    boundaries = {order["start_min"], order["end_min"]}
    for items in presences.values():
        for p in items:
            boundaries.add(p.start)
            boundaries.add(p.end)
    points = sorted(boundaries)

    raw: list[dict] = []
    for start, end in zip(points, points[1:]):
        if start >= end:
            continue
        primary_cover = [
            p for p in presences["primary"] if p.start <= start and p.end >= end
        ]
        review_cover = [
            p for p in presences["review"] if p.start <= start and p.end >= end
        ]
        primary = primary_cover[0] if primary_cover else None
        review = review_cover[0] if review_cover else None
        missing = []
        if primary is None:
            missing.append("primary")
        if review is None:
            missing.append("review")

        conflict = None
        if primary is not None and review is not None:
            if primary.worker_id == review.worker_id:
                conflict = "same_worker_both_roles"
                status = "conflict_same_worker"
            else:
                status = "effective"
        else:
            status = "pending_explanation"

        minutes = end - start
        raw.append(
            {
                "start": from_minute(start),
                "end": from_minute(end),
                "start_min": start,
                "end_min": end,
                "minutes": minutes,
                "status": status,
                "missing_roles": missing,
                "conflict": conflict,
                "primary": _presence_dict(primary) if primary else None,
                "review": _presence_dict(review) if review else None,
                "primary_amount_cents": (
                    minutes * order["primary_price_cents"]
                    if status == "effective"
                    else 0
                ),
                "review_amount_cents": (
                    minutes * order["review_price_cents"]
                    if status == "effective"
                    else 0
                ),
            }
        )

    segments = _merge_segments(raw)
    effective_minutes = sum(
        s["minutes"] for s in segments if s["status"] == "effective"
    )
    pending_minutes = sum(
        s["minutes"] for s in segments if s["status"] == "pending_explanation"
    )
    conflict_minutes = sum(
        s["minutes"] for s in segments if s["status"].startswith("conflict")
    )
    projected = sum(
        s["primary_amount_cents"] + s["review_amount_cents"]
        for s in segments
        if s["status"] == "effective"
    )

    return {
        "order": {
            "id": order["id"],
            "customer": order["customer"],
            "start": from_minute(order["start_min"]),
            "end": from_minute(order["end_min"]),
            "start_min": order["start_min"],
            "end_min": order["end_min"],
            "primary_price_cents_per_minute": order["primary_price_cents"],
            "review_price_cents_per_minute": order["review_price_cents"],
            "prices_frozen_at": order["prices_frozen_at"],
        },
        "booked_minutes": order["end_min"] - order["start_min"],
        "effective_minutes": effective_minutes,
        "pending_explanation_minutes": pending_minutes,
        "conflict_minutes": conflict_minutes,
        "projected_amount_cents": projected,
        "segments": segments,
        "pending_explanation": [
            {
                "start": s["start"],
                "end": s["end"],
                "start_min": s["start_min"],
                "end_min": s["end_min"],
                "minutes": s["minutes"],
                "missing_roles": s["missing_roles"],
                "present": {
                    "primary": s["primary"],
                    "review": s["review"],
                },
                "message": "双岗未同时在场，该时段待解释，不计酬",
            }
            for s in segments
            if s["status"] == "pending_explanation"
        ],
        "conflicts": [
            {
                "start": s["start"],
                "end": s["end"],
                "start_min": s["start_min"],
                "end_min": s["end_min"],
                "minutes": s["minutes"],
                "type": s["conflict"],
                "message": "同一工人在同一时段承担两个岗位，违反双岗不同人要求",
            }
            for s in segments
            if s["status"].startswith("conflict")
        ],
        "open_reports": open_reports,
    }


# ---------------------------------------------------------------------------
# paid sources for one worker in one order


def _merge_sources(sources: list[Source]) -> list[Source]:
    ordered = sorted(sources, key=lambda s: (s.start, s.end, s.role, s.assignment_id))
    merged: list[Source] = []
    for source in ordered:
        if merged:
            last = merged[-1]
            if last.key() == source.key() and last.end == source.start:
                merged[-1] = Source(
                    order_id=last.order_id,
                    role=last.role,
                    worker_id=last.worker_id,
                    worker_name=last.worker_name,
                    assignment_id=last.assignment_id,
                    assignment_version_id=last.assignment_version_id,
                    attendance_version_id=last.attendance_version_id,
                    start=last.start,
                    end=source.end,
                    price_cents=last.price_cents,
                )
                continue
        merged.append(source)
    return merged


def worker_sources_for_order(
    conn: sqlite3.Connection,
    order: sqlite3.Row,
    worker_id: int,
    *,
    period_start: int | None = None,
    period_end: int | None = None,
) -> tuple[list[Source], list[dict]]:
    presences, open_reports = load_presences(conn, order)
    assert_role_disjoint(order["id"], presences)

    worker = get_worker(conn, worker_id)
    order_prices = {
        "primary": order["primary_price_cents"],
        "review": order["review_price_cents"],
    }

    sources: list[Source] = []
    for role in ROLES:
        other_ranges = normalise(
            [(p.start, p.end) for p in presences[OTHER_ROLE[role]]]
        )
        for presence in presences[role]:
            if presence.worker_id != worker_id:
                continue
            for start, end in intersect(
                [(presence.start, presence.end)], other_ranges
            ):
                if period_start is not None:
                    start = max(start, period_start)
                if period_end is not None:
                    end = min(end, period_end)
                if start < end:
                    sources.append(
                        Source(
                            order_id=order["id"],
                            role=role,
                            worker_id=worker_id,
                            worker_name=worker["name"],
                            assignment_id=presence.assignment_id,
                            assignment_version_id=presence.assignment_version_id,
                            attendance_version_id=presence.attendance_version_id,
                            start=start,
                            end=end,
                            price_cents=order_prices[role],
                        )
                    )
    # Drop open-report notes that do not belong to this worker.
    notes = [n for n in open_reports if n["worker_id"] == worker_id]
    return _merge_sources(sources), notes


def find_conflicts(sources: list[Source]) -> list[dict]:
    """All regions covered by >= 2 paid sources of the same worker.

    The overlap is computed over the evidence itself (not over insertion
    order), and every contributing source is returned.  Callers must block
    settlement rather than pick one; there is no "first record wins" rule.
    """
    if len(sources) < 2:
        return []
    points = sorted({s.start for s in sources} | {s.end for s in sources})
    regions: list[tuple[int, int, tuple[int, ...]]] = []
    for start, end in zip(points, points[1:]):
        covering = tuple(
            index
            for index, source in enumerate(sources)
            if source.start <= start and source.end >= end
        )
        if len(covering) < 2:
            continue
        if regions and regions[-1][1] == start and regions[-1][2] == covering:
            regions[-1] = (regions[-1][0], end, covering)
        else:
            regions.append((start, end, covering))

    conflicts = []
    for start, end, covering in regions:
        conflicts.append(
            {
                "start": from_minute(start),
                "end": from_minute(end),
                "start_min": start,
                "end_min": end,
                "minutes": end - start,
                "message": "同一工人同一分钟存在多个计酬来源，本期不能结算",
                "sources": [
                    source_dict(sources[index]) for index in covering
                ],
            }
        )
    return conflicts


def source_dict(source: Source) -> dict:
    return {
        "order_id": source.order_id,
        "role": source.role,
        "worker_id": source.worker_id,
        "worker_name": source.worker_name,
        "assignment_id": source.assignment_id,
        "assignment_version_id": source.assignment_version_id,
        "attendance_version_id": source.attendance_version_id,
        "start": from_minute(source.start),
        "end": from_minute(source.end),
        "start_min": source.start,
        "end_min": source.end,
        "minutes": source.minutes,
        "price_cents_per_minute": source.price_cents,
        "amount_cents": source.amount_cents,
    }


def aggregate_lines(sources: list[Source]) -> list[dict]:
    aggregated: dict[tuple[int, str], dict] = {}
    for source in sources:
        key = (source.order_id, source.role)
        line = aggregated.setdefault(
            key,
            {
                "order_id": source.order_id,
                "role": source.role,
                "minutes": 0,
                "price_cents_per_minute": source.price_cents,
                "amount_cents": 0,
            },
        )
        line["minutes"] += source.minutes
        line["amount_cents"] += source.amount_cents
    return [
        aggregated[key] for key in sorted(aggregated, key=lambda k: (k[0], k[1]))
    ]


# ---------------------------------------------------------------------------
# worker / period computation


def candidate_orders(
    conn: sqlite3.Connection, worker_id: int, period_start: int, period_end: int
) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT DISTINCT a.order_id
        FROM assignment_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE av.worker_id = ?
          AND av.superseded_by IS NULL
          AND av.start_min < ?
          AND av.end_min > ?
        ORDER BY a.order_id
        """,
        (worker_id, period_end, period_start),
    ).fetchall()
    orders = []
    for row in rows:
        orders.append(get_order(conn, row["order_id"]))
    return orders


def compute_worker_period(
    conn: sqlite3.Connection,
    worker_id: int,
    period: sqlite3.Row,
    *,
    extra_order_ids: list[int] | None = None,
) -> dict:
    """Everything the worker earned in ``period`` plus what could not be paid.

    Conflicts are detected on the *unclipped* evidence over every candidate
    order, then filtered to those that touch this period.  A conflict that lies
    wholly in another period must not block this one, and clipping evidence to
    the period must not hide a real overlap at a period boundary.
    """
    get_worker(conn, worker_id)
    paid_orders = candidate_orders(
        conn, worker_id, period["start_min"], period["end_min"]
    )
    paid_order_ids = {order["id"] for order in paid_orders}

    # Orders carried over from a prior settlement are used *only* for evidence
    # and conflict detection; they must never add payable minutes here.
    evidence_orders = list(paid_orders)
    for extra_id in extra_order_ids or []:
        if extra_id not in paid_order_ids:
            evidence_orders.append(get_order(conn, extra_id))

    full_sources: list[Source] = []
    paid_sources: list[Source] = []
    notes: list[dict] = []
    pending: list[dict] = []
    per_order: list[dict] = []

    for order in evidence_orders:
        sources, order_notes = worker_sources_for_order(conn, order, worker_id)
        notes.extend(order_notes)
        full_sources.extend(sources)

        is_paid_order = order["id"] in paid_order_ids
        if is_paid_order:
            timeline = order_timeline(conn, order)
            for segment in timeline["pending_explanation"]:
                # Only report a gap that actually concerns this worker: they
                # are on site for their own role and the *partner* is missing.
                present_here = any(
                    segment["present"][role]
                    and segment["present"][role]["worker_id"] == worker_id
                    for role in ROLES
                )
                if not present_here:
                    continue
                start = max(segment["start_min"], period["start_min"])
                end = min(segment["end_min"], period["end_min"])
                if start < end:
                    pending.append(
                        {
                            "order_id": order["id"],
                            "start": from_minute(start),
                            "end": from_minute(end),
                            "start_min": start,
                            "end_min": end,
                            "minutes": end - start,
                            "missing_roles": segment["missing_roles"],
                            "present": segment["present"],
                            "message": segment["message"],
                        }
                    )

        clipped = (
            [
                _clip(source, period["start_min"], period["end_min"])
                for source in sources
            ]
            if is_paid_order
            else []
        )
        clipped = [source for source in clipped if source is not None]
        paid_sources.extend(clipped)

        if not sources and not order_notes:
            continue
        per_order.append(
            {
                "order_id": order["id"],
                "customer": order["customer"],
                "order_start": from_minute(order["start_min"]),
                "order_end": from_minute(order["end_min"]),
                "minutes": sum(s.minutes for s in clipped),
                "amount_cents": sum(s.amount_cents for s in clipped),
                "in_this_period": is_paid_order,
            }
        )

    full_sources.sort(key=lambda s: (s.start, s.end, s.order_id, s.role, s.assignment_id))
    paid_sources.sort(
        key=lambda s: (s.start, s.end, s.order_id, s.role, s.assignment_id)
    )
    all_conflicts = find_conflicts(full_sources)
    conflicts = [
        conflict
        for conflict in all_conflicts
        if conflict["start_min"] < period["end_min"]
        and conflict["end_min"] > period["start_min"]
    ]

    lines = aggregate_lines(paid_sources)
    return {
        "worker_id": worker_id,
        "period_id": period["id"],
        "period": {
            "id": period["id"],
            "label": period["label"],
            "start_date": period["start_date"],
            "end_date": period["end_date"],
            "start": from_minute(period["start_min"]),
            "end": from_minute(period["end_min"]),
        },
        "orders": per_order,
        "sources": [source_dict(s) for s in paid_sources],
        "lines": lines,
        "total_minutes": sum(s.minutes for s in paid_sources),
        "total_amount_cents": sum(s.amount_cents for s in paid_sources),
        "conflicts": conflicts,
        "has_conflict": bool(conflicts),
        "pending_explanation": pending,
        "open_reports": notes,
        "_sources": paid_sources,
        "_orders": [order["id"] for order in paid_orders],
        "_extra_order_ids": [
            order["id"] for order in evidence_orders if order["id"] not in paid_order_ids
        ],
    }


def _clip(source: Source, start: int, end: int) -> Source | None:
    new_start = max(source.start, start)
    new_end = min(source.end, end)
    if new_start >= new_end:
        return None
    if new_start == source.start and new_end == source.end:
        return source
    return Source(
        order_id=source.order_id,
        role=source.role,
        worker_id=source.worker_id,
        worker_name=source.worker_name,
        assignment_id=source.assignment_id,
        assignment_version_id=source.assignment_version_id,
        attendance_version_id=source.attendance_version_id,
        start=new_start,
        end=new_end,
        price_cents=source.price_cents,
    )


# ---------------------------------------------------------------------------
# "already accounted" baseline for adjustments


def accounted_baseline(conn: sqlite3.Connection, settlement_id: int) -> dict:
    """Per order+role values already accounted for on a settled period.

    Starts from the immutable settlement lines and overlays the newest
    adjustment line *per key* across every adjustment (adjustments are applied
    in id order).  A repeated correction therefore only settles the
    still-outstanding difference -- previously granted amounts are never
    granted twice and the original settlement row is never modified.
    """
    baseline: dict[tuple[int, str], dict] = {}
    for line in conn.execute(
        "SELECT * FROM settlement_lines WHERE settlement_id = ?",
        (settlement_id,),
    ):
        baseline[(line["order_id"], line["role"])] = {
            "minutes": line["minutes"],
            "amount_cents": line["amount_cents"],
            "price_cents_per_minute": line["price_cents"],
        }

    for adjustment in conn.execute(
        "SELECT id FROM adjustments WHERE settlement_id = ? ORDER BY id",
        (settlement_id,),
    ):
        for line in conn.execute(
            "SELECT * FROM adjustment_lines WHERE adjustment_id = ?",
            (adjustment["id"],),
        ):
            key = (line["order_id"], line["role"])
            price = baseline.get(key, {}).get("price_cents_per_minute")
            if price is None and line["new_minutes"]:
                price = line["new_amount_cents"] // line["new_minutes"]
            baseline[key] = {
                "minutes": line["new_minutes"],
                "amount_cents": line["new_amount_cents"],
                "price_cents_per_minute": price or 0,
            }
    return baseline


def outstanding_differences(
    conn: sqlite3.Connection, settlement_id: int, computation: dict
) -> list[dict]:
    baseline = accounted_baseline(conn, settlement_id)
    current = {
        (line["order_id"], line["role"]): line for line in computation["lines"]
    }
    keys = sorted(set(baseline) | set(current))
    rows = []
    for key in keys:
        prior = baseline.get(key)
        now = current.get(key)
        prior_minutes = prior["minutes"] if prior else 0
        prior_amount = prior["amount_cents"] if prior else 0
        new_minutes = now["minutes"] if now else 0
        new_amount = now["amount_cents"] if now else 0
        delta_minutes = new_minutes - prior_minutes
        delta_amount = new_amount - prior_amount
        if delta_minutes == 0 and delta_amount == 0:
            continue
        price = (
            now["price_cents_per_minute"]
            if now
            else (prior["price_cents_per_minute"] if prior else 0)
        )
        rows.append(
            {
                "order_id": key[0],
                "role": key[1],
                "price_cents_per_minute": price,
                "prior_minutes": prior_minutes,
                "prior_amount_cents": prior_amount,
                "new_minutes": new_minutes,
                "new_amount_cents": new_amount,
                "delta_minutes": delta_minutes,
                "delta_amount_cents": delta_amount,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# evidence snapshots


def _order_evidence(conn: sqlite3.Connection, order_ids: list[int]) -> dict:
    orders = []
    assignment_versions = []
    attendance_versions = []
    for order_id in order_ids:
        order = get_order(conn, order_id)
        orders.append(
            {
                "id": order["id"],
                "customer": order["customer"],
                "start_min": order["start_min"],
                "end_min": order["end_min"],
                "primary_price_cents": order["primary_price_cents"],
                "review_price_cents": order["review_price_cents"],
                "prices_frozen_at": order["prices_frozen_at"],
            }
        )
        for av in conn.execute(
            """
            SELECT av.* FROM assignment_versions av
            JOIN assignments a ON a.id = av.assignment_id
            WHERE a.order_id = ? AND av.superseded_by IS NULL
            ORDER BY av.id
            """,
            (order_id,),
        ):
            assignment_versions.append(
                {
                    "id": av["id"],
                    "assignment_id": av["assignment_id"],
                    "order_id": order_id,
                    "revision_no": av["revision_no"],
                    "role": av["role"],
                    "worker_id": av["worker_id"],
                    "start_min": av["start_min"],
                    "end_min": av["end_min"],
                }
            )
            for att in conn.execute(
                """
                SELECT * FROM attendance_versions
                WHERE assignment_id = ? AND superseded_by IS NULL
                ORDER BY id
                """,
                (av["assignment_id"],),
            ):
                attendance_versions.append(
                    {
                        "id": att["id"],
                        "assignment_id": att["assignment_id"],
                        "worker_id": att["worker_id"],
                        "revision_no": att["revision_no"],
                        "check_in_min": att["check_in_min"],
                        "check_out_min": att["check_out_min"],
                    }
                )
    return {
        "orders": orders,
        "assignment_versions": assignment_versions,
        "attendance_versions": attendance_versions,
    }


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def build_settlement_snapshot(
    conn: sqlite3.Connection,
    worker_id: int,
    period: sqlite3.Row,
    computation: dict,
    *,
    note: str | None = None,
    acknowledged_pending: bool = False,
) -> tuple[dict, str]:
    version_row = conn.execute(
        "SELECT version FROM evidence_state WHERE id = 1"
    ).fetchone()
    evidence = _order_evidence(conn, computation["_orders"])
    snapshot = {
        "schema": 1,
        "kind": "settlement",
        "worker_id": worker_id,
        "period": {
            "id": period["id"],
            "label": period["label"],
            "start_date": period["start_date"],
            "end_date": period["end_date"],
            "start_min": period["start_min"],
            "end_min": period["end_min"],
        },
        "note": note,
        "evidence_version": int(version_row["version"]),
        **evidence,
        "computed": {
            "sources": computation["sources"],
            "lines": computation["lines"],
            "total_minutes": computation["total_minutes"],
            "total_amount_cents": computation["total_amount_cents"],
            # Kept for the audit trail: these minutes were NOT paid.
            "pending_explanation": computation["pending_explanation"],
            "pending_explanation_acknowledged": acknowledged_pending,
            "open_reports": computation["open_reports"],
        },
    }
    return snapshot, digest(snapshot)


def build_adjustment_snapshot(
    conn: sqlite3.Connection,
    settlement: sqlite3.Row,
    period: sqlite3.Row,
    computation: dict,
    prior_adjustments: list[sqlite3.Row],
    *,
    reason: str | None = None,
    acknowledged_pending: bool = False,
) -> tuple[dict, str]:
    version_row = conn.execute(
        "SELECT version FROM evidence_state WHERE id = 1"
    ).fetchone()
    # Evidence for every order touched by the settlement or the new
    # computation, so a line that drops to zero (or appears) is still backed by
    # the version rows that justified it.
    order_ids = sorted(set(computation["_orders"]) | set(computation["_extra_order_ids"]))
    evidence = _order_evidence(conn, order_ids)
    snapshot = {
        "schema": 1,
        "kind": "adjustment",
        "worker_id": settlement["worker_id"],
        "reason": reason,
        "period": {
            "id": period["id"],
            "label": period["label"],
            "start_date": period["start_date"],
            "end_date": period["end_date"],
            "start_min": period["start_min"],
            "end_min": period["end_min"],
        },
        "settlement": {
            "id": settlement["id"],
            "total_minutes": settlement["total_minutes"],
            "total_amount_cents": settlement["total_amount_cents"],
            "evidence_version": settlement["evidence_version"],
            "evidence_digest": settlement["evidence_digest"],
        },
        "prior_adjustments": [
            {
                "id": row["id"],
                "delta_minutes": row["delta_minutes"],
                "delta_amount_cents": row["delta_amount_cents"],
            }
            for row in prior_adjustments
        ],
        "evidence_version": int(version_row["version"]),
        **evidence,
        "computed": {
            "sources": computation["sources"],
            "lines": computation["lines"],
            "total_minutes": computation["total_minutes"],
            "total_amount_cents": computation["total_amount_cents"],
            "pending_explanation": computation["pending_explanation"],
            "pending_explanation_acknowledged": acknowledged_pending,
            "open_reports": computation["open_reports"],
        },
    }
    return snapshot, digest(snapshot)
