"""Absence rescue ("缺勤救单"): planning, optimization and lifecycle rules.

A rescue plan covers one batch of at most 12 orders.  The planner may move
workers between orders ("borrow" a worker from another order in the same
batch) as long as every lent post is itself refilled.  An order is *rescued*
only when both of its roles keep a valid worker for the whole appointment
window; otherwise none of its original assignments change.

Optimization is lexicographic:

1. maximize the number of rescued (affected) orders;
2. among equally good plans, minimize the number of swapped posts.

Everything here works on integer-minute half-open intervals ``[start, end)``,
the same convention as the rest of the service.
"""

from __future__ import annotations

import itertools
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from . import calc
from .errors import ConflictError, NotFound

ROLES = ("primary", "review")
OTHER_ROLE = {"primary": "review", "review": "primary"}
ACTIVE_STATUSES = ("open", "confirmed")
# Upper bound on backtracking nodes per feasibility/matching call.  The
# realistic search space (at most 24 slots, a handful of hand-picked
# candidates) is exhausted far below this; the cap only bounds pathological
# requests with very large candidate lists, where the always-valid do-nothing
# arrangement is used instead of an unprovable optimum.
MATCH_NODE_BUDGET = 200_000


class _BudgetExhausted(Exception):
    pass


def now_minute() -> int:
    return int(datetime.now(timezone.utc).timestamp()) // 60


def overlaps(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Half-open interval overlap (touching boundaries do not overlap)."""
    return start_a < end_b and end_a > start_b


# ---------------------------------------------------------------------------
# state loaded for one batch
#


@dataclass(frozen=True)
class Absence:
    worker_id: int
    start: int
    end: int


@dataclass(frozen=True)
class Slot:
    order_id: int
    role: str
    assignment_id: int
    baseline_version_id: int
    start: int
    end: int
    original_worker: int


@dataclass
class OrderState:
    index: int
    order_id: int
    order_start: int
    order_end: int
    slots: dict[str, Slot]
    # role -> candidate worker ids (originals are always implicit options).
    candidates: dict[str, list[int]]
    affected: bool
    # Absent workers whose leave overlaps this order's appointment window.
    absent_workers: set[int]


@dataclass
class BatchState:
    orders: list[OrderState]
    absences: list[Absence]
    # worker_id -> list of (start, end, source description) fixed blocks that
    # only constrain *new* takeovers: current assignments outside the batch
    # and other plans' active reservations.
    obstacles: dict[int, list[tuple[int, int, str]]]
    order_ids: set[int]
    assignment_ids: set[int]

    @property
    def slots(self) -> list[Slot]:
        return [order.slots[role] for order in self.orders for role in ROLES]

    def order_by_id(self, order_id: int) -> OrderState:
        return next(order for order in self.orders if order.order_id == order_id)


def _has_any_attendance(conn: sqlite3.Connection, order_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM attendance_versions atv
        JOIN assignments a ON a.id = atv.assignment_id
        WHERE a.order_id = ?
        LIMIT 1
        """,
        (order_id,),
    ).fetchone()
    return row is not None


def load_batch_state(
    conn: sqlite3.Connection,
    order_entries: list[dict],
    absences: list[Absence],
    *,
    exclude_plan_id: int | None = None,
) -> BatchState:
    """Validate every order in the batch and load everything the solver needs.

    Raises a single 409 listing every ineligible order so the dispatcher can
    correct the request once instead of discovering problems one by one.
    """
    absent_ids = {absence.worker_id for absence in absences}
    for worker_id in absent_ids:
        calc.get_worker(conn, worker_id)

    orders: list[OrderState] = []
    invalid: list[dict] = []
    involved_workers: set[int] = set(absent_ids)
    order_ids: set[int] = set()
    assignment_ids: set[int] = set()

    for index, entry in enumerate(order_entries):
        order_id = entry["order_id"]
        candidates_in = entry.get("candidates") or {}
        reasons: list[str] = []
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise NotFound(f"订单 {order_id} 不存在", details={"order_id": order_id})

        if now_minute() >= order["start_min"]:
            reasons.append("appointment_started")

        if _has_any_attendance(conn, order_id):
            reasons.append("attendance_exists")

        current_rows = conn.execute(
            """
            SELECT av.* FROM assignment_versions av
            JOIN assignments a ON a.id = av.assignment_id
            WHERE a.order_id = ? AND av.superseded_by IS NULL
            ORDER BY av.role, av.id
            """,
            (order_id,),
        ).fetchall()
        by_role: dict[str, list[sqlite3.Row]] = {"primary": [], "review": []}
        for row in current_rows:
            by_role.setdefault(row["role"], []).append(row)

        slots: dict[str, Slot] = {}
        if len(by_role["primary"]) != 1 or len(by_role["review"]) != 1:
            reasons.append("not_exactly_one_dispatch_per_role")
        else:
            primary_row, review_row = by_role["primary"][0], by_role["review"][0]
            if primary_row["worker_id"] == review_row["worker_id"]:
                reasons.append("same_worker_both_roles")
            for role, row in (
                ("primary", primary_row),
                ("review", review_row),
            ):
                if (
                    row["start_min"] != order["start_min"]
                    or row["end_min"] != order["end_min"]
                ):
                    reasons.append(f"{role}_interval_mismatch")
                slots[role] = Slot(
                    order_id=order_id,
                    role=role,
                    assignment_id=row["assignment_id"],
                    baseline_version_id=row["id"],
                    start=row["start_min"],
                    end=row["end_min"],
                    original_worker=row["worker_id"],
                )
                assignment_ids.add(row["assignment_id"])
                involved_workers.add(row["worker_id"])

        candidates: dict[str, list[int]] = {}
        for role in ROLES:
            worker_ids = candidates_in.get(role, []) or []
            seen: set[int] = set()
            deduped: list[int] = []
            for worker_id in worker_ids:
                calc.get_worker(conn, worker_id)
                if worker_id in seen:
                    continue
                seen.add(worker_id)
                deduped.append(worker_id)
                involved_workers.add(worker_id)
            candidates[role] = deduped

        if reasons:
            invalid.append({"order_id": order_id, "reasons": reasons})
            continue

        absent_here = {
            absence.worker_id
            for absence in absences
            if overlaps(
                order["start_min"],
                order["end_min"],
                absence.start,
                absence.end,
            )
        }
        current_workers = {slots[role].original_worker for role in ROLES}
        affected = bool(absent_here & current_workers)
        orders.append(
            OrderState(
                index=index,
                order_id=order_id,
                order_start=order["start_min"],
                order_end=order["end_min"],
                slots=slots,
                candidates=candidates,
                affected=affected,
                absent_workers=absent_here,
            )
        )
        order_ids.add(order_id)

    if invalid:
        raise ConflictError(
            "批内存在不满足救单前提的订单",
            details={"code": "rescue_order_ineligible", "invalid_orders": invalid},
        )

    obstacles = _load_obstacles(
        conn, involved_workers, order_ids, exclude_plan_id=exclude_plan_id
    )
    return BatchState(
        orders=orders,
        absences=list(absences),
        obstacles=obstacles,
        order_ids=order_ids,
        assignment_ids=assignment_ids,
    )


def _load_obstacles(
    conn: sqlite3.Connection,
    worker_ids: set[int],
    batch_order_ids: set[int],
    *,
    exclude_plan_id: int | None,
) -> dict[int, list[tuple[int, int, str]]]:
    obstacles: dict[int, list[tuple[int, int, str]]] = {
        worker_id: [] for worker_id in worker_ids
    }
    if not worker_ids:
        return obstacles

    placeholders = ",".join("?" for _ in worker_ids)
    order_placeholders = ",".join("?" for _ in batch_order_ids) or "SELECT NULL"
    # Current dispatch outside the batch stays in force until this plan (or
    # another plan) actually publishes, so a takeover may not collide with it.
    assignment_rows = conn.execute(
        f"""
        SELECT av.worker_id, av.start_min, av.end_min, av.assignment_id, a.order_id
        FROM assignment_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE av.superseded_by IS NULL
          AND av.worker_id IN ({placeholders})
          AND a.order_id NOT IN ({order_placeholders})
        """,
        tuple(worker_ids) + tuple(batch_order_ids),
    ).fetchall()
    for row in assignment_rows:
        obstacles[row["worker_id"]].append(
            (
                row["start_min"],
                row["end_min"],
                f"current_assignment:{row['assignment_id']}",
            )
        )

    # Other unpublished plans' confirmed reservations are already held.
    reservation_rows = conn.execute(
        f"""
        SELECT rr.* FROM rescue_reservations rr
        JOIN rescue_plans rp ON rp.id = rr.plan_id
        WHERE rp.status IN ('open', 'confirmed')
          AND rr.worker_id IN ({placeholders})
          AND (? IS NULL OR rr.plan_id <> ?)
        """,
        tuple(worker_ids) + (exclude_plan_id, exclude_plan_id),
    ).fetchall()
    for row in reservation_rows:
        obstacles[row["worker_id"]].append(
            (
                row["start_min"],
                row["end_min"],
                f"rescue_reservation:{row['plan_id']}",
            )
        )
    return obstacles


# ---------------------------------------------------------------------------
# optimization
#


def _worker_absent_during(
    absences: list[Absence], worker_id: int, start: int, end: int
) -> bool:
    return any(
        absence.worker_id == worker_id and overlaps(start, end, absence.start, absence.end)
        for absence in absences
    )


def _slot_domain(state: BatchState, slot: Slot, absences: list[Absence]) -> list[int]:
    """Legal workers for a slot as a new takeover, original worker first."""
    values = [slot.original_worker]
    for worker_id in state.order_by_id(slot.order_id).candidates[slot.role]:
        if worker_id in values:
            continue
        if _worker_absent_during(absences, worker_id, slot.start, slot.end):
            continue
        if any(
            overlaps(slot.start, slot.end, start, end)
            for start, end, _source in state.obstacles.get(worker_id, ())
        ):
            continue
        values.append(worker_id)
    return values


def _matching(
    component_slots: list[Slot],
    domains: dict[Slot, list[int]],
    fixed: dict[Slot, int] | None = None,
    allowed_workers: dict[Slot, set[int]] | None = None,
) -> dict[Slot, int] | None:
    """Feasible slot->worker assignment inside one overlap component.

    Two constraints coexist:

    * **Original posts are grandfathered.**  A worker may keep every original
      slot they already hold, even when those slots overlap across orders;
      that dispatch is current evidence and is not itself a "new takeover".
    * **New takeovers are injective.**  A worker moved into a slot they did not
      originally hold must not collide with any other slot they occupy in the
      same window, whether that occupancy is an original post or another
      takeover.

    Each slot therefore owns a *private* node for its original worker (always
    matchable by that slot alone), while every non-original candidate is a
    *shared* node usable by at most one slot.  Kuhn's algorithm finds a
    complete assignment, honoring fixed slots and per-slot allow-lists.
    """
def _matching(
    component_slots: list[Slot],
    domains: dict[Slot, list[int]],
    fixed: dict[Slot, int] | None = None,
    allowed_workers: dict[Slot, set[int]] | None = None,
    *,
    minimize_swaps: bool = False,
) -> dict[Slot, int] | None:
    """Feasible slot->worker assignment inside one overlap component.

    Within one half-open window each worker is in exactly one of two roles:

    * **keeper** -- retains every original post and takes no new slot;
    * **mover** -- gives up all original posts in the component and occupies
      exactly one (non-original) slot; every freed original post must be
      refilled by another worker.

    A placement is therefore valid iff no worker is used on a non-original
    slot while also occupying any other slot of the component.  The component
    holds at most 24 slots, so backtracking with the minimum-domain heuristic
    and original-worker-first value ordering is exact and fast.  With
    ``minimize_swaps`` set, branch-and-bound returns the feasible placement
    with the fewest posts moved off their original worker.
    """
    fixed = fixed or {}

    def effective_domain(slot: Slot) -> list[int]:
        if slot in fixed:
            return [fixed[slot]]
        values = domains[slot]
        if allowed_workers is not None:
            allow = allowed_workers.get(slot)
            if allow is not None:
                values = [w for w in values if w in allow]
        return values

    live_domains = {slot: list(effective_domain(slot)) for slot in component_slots}
    placement: dict[Slot, int] = {}
    nodes = 0
    best_placement: dict[Slot, int] | None = None
    best_swaps = len(component_slots) + 1

    def current_swaps() -> int:
        return sum(
            1 for slot, worker_id in placement.items()
            if worker_id != slot.original_worker
        )

    def can_place(slot: Slot, worker_id: int) -> bool:
        for other, other_worker in placement.items():
            if other is slot or other_worker != worker_id:
                continue
            other_is_original = other.original_worker == worker_id
            slot_is_original = slot.original_worker == worker_id
            if other_is_original and slot_is_original:
                continue  # grandfathered co-holding of own posts
            return False
        return True

    def recurse(remaining: list[Slot]) -> None:
        nonlocal nodes, best_placement, best_swaps
        nodes += 1
        if nodes > MATCH_NODE_BUDGET:
            raise _BudgetExhausted
        if not remaining:
            swaps = current_swaps()
            if swaps < best_swaps:
                best_swaps = swaps
                best_placement = dict(placement)
            return
        if minimize_swaps and current_swaps() >= best_swaps:
            return  # cannot improve the incumbent any further
        target = min(remaining, key=lambda slot: len(live_domains[slot]))
        for worker_id in live_domains[target]:
            if not can_place(target, worker_id):
                continue
            placement[target] = worker_id
            recurse([slot for slot in remaining if slot is not target])
            del placement[target]
            # First-solution short circuit when optimization is not requested.
            if not minimize_swaps and best_placement is not None:
                return

    recurse(list(component_slots))
    return best_placement


def solve(state: BatchState) -> dict:
    """Compute the lexicographically best arrangement with bipartite matching.

    Slots whose windows overlap form a component (a clique); across components
    windows are disjoint, so one worker may legally appear in both and the
    components can be solved independently.

    Objective per whole batch: maximize rescued affected orders, then minimize
    swapped posts.  Phase 1 finds the largest rescue set greedily (each added
    rescue is checked with a fresh feasibility matching); phase 2 then matches
    every component while maximizing the number of slots that keep their
    original worker, which minimizes swaps.
    """
    absences = state.absences
    slots = state.slots
    domains = {slot: _slot_domain(state, slot, absences) for slot in slots}

    # Build overlap components via union-find on slot indices.
    parent = list(range(len(slots)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for i, left in enumerate(slots):
        for j in range(i + 1, len(slots)):
            if overlaps(
                left.start, left.end, slots[j].start, slots[j].end
            ):
                union(i, j)
    components: dict[int, list[Slot]] = {}
    for index, slot in enumerate(slots):
        components.setdefault(find(index), []).append(slot)

    def non_absent_workers(slot: Slot) -> set[int]:
        return {
            worker_id
            for worker_id in domains[slot]
            if not _worker_absent_during(
                absences, worker_id, slot.start, slot.end
            )
        }

    affected_orders = [order for order in state.orders if order.affected]

    def safe_matching(
        component: list[Slot],
        *,
        fixed: dict[Slot, int] | None = None,
        allowed_workers: dict[Slot, set[int]] | None = None,
        minimize_swaps: bool = False,
    ) -> dict[Slot, int] | None:
        """Matching that treats a blown search budget as "not proven".

        On budget exhaustion the caller cannot rely on an optimum, so the
        conservative result is ``None`` (treat the arrangement as infeasible
        rather than emit an unprovable plan).  The do-nothing arrangement,
        which never needs a search, always remains available as the fallback.
        """
        try:
            return _matching(
                component,
                domains,
                fixed=fixed,
                allowed_workers=allowed_workers,
                minimize_swaps=minimize_swaps,
            )
        except _BudgetExhausted:
            return None

    def required_rescue_allowed(required_ids: set[int]) -> dict[Slot, set[int]]:
        """Per-slot allow-list that *requires* the given orders to be rescued.

        Slots of a required order may only use non-absent workers (so both its
        roles are guaranteed covered).  Every other slot keeps its full legal
        domain: an order not in the required set is free to swap roles (it may
        lend a worker or be refilled), and whether it incidentally ends up
        rescued is evaluated on the resulting assignment rather than forced.
        """
        allowed: dict[Slot, set[int]] = {}
        for order in affected_orders:
            for role in ROLES:
                slot = order.slots[role]
                if order.order_id in required_ids:
                    allowed[slot] = non_absent_workers(slot)
        return allowed

    def minimum_swap_assignment(
        allowed_workers: dict[Slot, set[int]],
    ) -> dict[Slot, int] | None:
        """Per-component minimum-swap matching combined into one assignment.

        Components have disjoint windows and never constrain each other, so
        minimizing swaps inside each component minimizes the batch total.
        """
        combined: dict[Slot, int] = {}
        for component in components.values():
            matching = safe_matching(
                component,
                allowed_workers=allowed_workers,
                minimize_swaps=True,
            )
            if matching is None:
                return None
            combined.update(matching)
        return combined

    def assignment_rescued_count(assignment: dict[Slot, int]) -> int:
        return sum(
            1
            for order in affected_orders
            if all(
                not _worker_absent_during(
                    absences,
                    assignment[order.slots[role]],
                    order.slots[role].start,
                    order.slots[role].end,
                )
                for role in ROLES
            )
        )

    # Enumerate every required-rescue subset (at most 2**12 = 4096 for the
    # 12-order batch limit).  For each feasible subset take its minimum-swap
    # completion, then keep the result with the most actually-rescued orders
    # and, on ties, the fewest swaps.  Requiring a subset only restricts its
    # own slots; other orders keep full domains and may be rescued incidentally,
    # so the optimum is guaranteed to appear among the candidates evaluated.
    ordered_ids = sorted(order.order_id for order in affected_orders)
    best_key: tuple[int, int] = (-1, len(slots) + 1)
    final_assignment: dict[Slot, int] = {
        slot: slot.original_worker for slot in slots
    }
    for size in range(len(ordered_ids) + 1):
        for subset in itertools.combinations(ordered_ids, size):
            allowed = required_rescue_allowed(set(subset))
            candidate = minimum_swap_assignment(allowed)
            if candidate is None:
                continue
            rescued_count = assignment_rescued_count(candidate)
            swap_count = sum(
                1 for slot, worker_id in candidate.items()
                if worker_id != slot.original_worker
            )
            key = (rescued_count, -swap_count)
            if key > best_key:
                best_key = key
                final_assignment = candidate

    return _build_solution(state, final_assignment)


def _build_solution(state: BatchState, assignment: dict[Slot, int]) -> dict:
    swaps: list[dict] = []
    rescued_ids: list[int] = []
    unrescued: list[dict] = []
    takeover_workers: set[int] = set()

    for order in state.orders:
        order_rescued = True
        blocked_roles: list[str] = []
        for role in ROLES:
            slot = order.slots[role]
            worker_id = assignment[slot]
            swapped = worker_id != slot.original_worker
            if swapped:
                takeover_workers.add(worker_id)
            if _worker_absent_during(
                state.absences, worker_id, slot.start, slot.end
            ):
                order_rescued = False
                blocked_roles.append(role)
            swaps.append(
                {
                    "order_id": order.order_id,
                    "role": role,
                    "assignment_id": slot.assignment_id,
                    "baseline_version_id": slot.baseline_version_id,
                    "original_worker_id": slot.original_worker,
                    "new_worker_id": worker_id,
                    "start_min": slot.start,
                    "end_min": slot.end,
                    "swapped": swapped,
                }
            )
        if order.affected:
            if order_rescued:
                rescued_ids.append(order.order_id)
            else:
                unrescued.append(
                    {
                        "order_id": order.order_id,
                        "reasons": ["absent_worker_cannot_be_replaced"],
                        "blocked_roles": blocked_roles,
                    }
                )

    return {
        "swaps": swaps,
        "rescued_order_ids": rescued_ids,
        "unrescued": unrescued,
        "affected_order_ids": [
            order.order_id for order in state.orders if order.affected
        ],
        "unaffected_order_ids": [
            order.order_id for order in state.orders if not order.affected
        ],
        "takeover_worker_ids": sorted(takeover_workers),
    }


# ---------------------------------------------------------------------------
# reservations and plan lifecycle
#


def reservation_overlaps(
    conn: sqlite3.Connection,
    worker_id: int,
    start: int,
    end: int,
    *,
    exclude_plan_id: int | None = None,
) -> list[sqlite3.Row]:
    """Active (unpublished-plan) reservations colliding with a worker window."""
    return conn.execute(
        """
        SELECT rr.*, rp.status AS plan_status
        FROM rescue_reservations rr
        JOIN rescue_plans rp ON rp.id = rr.plan_id
        WHERE rr.worker_id = ?
          AND rr.start_min < ?
          AND rr.end_min > ?
          AND rp.status IN ('open', 'confirmed')
          AND (? IS NULL OR rr.plan_id <> ?)
        ORDER BY rr.plan_id, rr.start_min
        """,
        (worker_id, end, start, exclude_plan_id, exclude_plan_id),
    ).fetchall()


def invalidate_plans_for_order(
    conn: sqlite3.Connection, order_id: int, reason: str
) -> list[int]:
    """Retire every still-open plan touching an order whose evidence changed.

    Called when ordinary business (a new dispatch, an assignment correction,
    a check-in or an attendance correction) touches an order of an active
    rescue plan.  The plan can no longer execute as designed, so it is marked
    invalid and every reservation it held is released, in the same writer
    transaction as the business change.
    """
    plan_rows = conn.execute(
        "SELECT DISTINCT plan_id FROM rescue_plan_orders WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    invalidated = []
    for row in plan_rows:
        plan_id = row["plan_id"]
        status = conn.execute(
            "SELECT status FROM rescue_plans WHERE id = ?", (plan_id,)
        ).fetchone()["status"]
        if status not in ACTIVE_STATUSES:
            continue
        conn.execute("DELETE FROM rescue_reservations WHERE plan_id = ?", (plan_id,))
        conn.execute(
            """
            UPDATE rescue_plans
            SET status = 'invalid', invalidated_reason = ?, finalized_at = ?
            WHERE id = ?
            """,
            (reason, _now_text(), plan_id),
        )
        invalidated.append(plan_id)
    return invalidated


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# publish-time re-validation
#


def plan_violations(conn: sqlite3.Connection, plan_id: int) -> list[dict]:
    """Re-check every hard guarantee against the current live evidence.

    A non-empty result means the plan cannot publish; the caller marks it
    invalid and releases its reservations so no stale hold remains.
    """
    plan = conn.execute(
        "SELECT * FROM rescue_plans WHERE id = ?", (plan_id,)
    ).fetchone()
    if plan is None:
        raise NotFound(f"救单方案 {plan_id} 不存在", details={"plan_id": plan_id})

    violations: list[dict] = []
    swap_rows = conn.execute(
        "SELECT * FROM rescue_plan_swaps WHERE plan_id = ? ORDER BY order_id, role",
        (plan_id,),
    ).fetchall()
    absence_rows = conn.execute(
        "SELECT * FROM rescue_plan_absences WHERE plan_id = ?",
        (plan_id,),
    ).fetchall()
    absences = [
        Absence(row["worker_id"], row["start_min"], row["end_min"])
        for row in absence_rows
    ]
    current_minute = now_minute()

    per_order: dict[int, list[sqlite3.Row]] = {}
    for row in swap_rows:
        per_order.setdefault(row["order_id"], []).append(row)
    batch_order_ids = tuple(per_order.keys())
    batch_placeholders = ",".join("?" for _ in batch_order_ids) or "SELECT NULL"

    for order_id, rows in per_order.items():
        order = calc.get_order(conn, order_id)
        if current_minute >= order["start_min"]:
            violations.append(
                {"order_id": order_id, "code": "appointment_started"}
            )
        if _has_any_attendance(conn, order_id):
            violations.append(
                {"order_id": order_id, "code": "attendance_exists"}
            )

        final_workers: dict[str, int] = {}
        for row in rows:
            current = conn.execute(
                """
                SELECT * FROM assignment_versions
                WHERE id = ? AND superseded_by IS NULL
                """,
                (row["baseline_version_id"],),
            ).fetchone()
            if current is None:
                violations.append(
                    {
                        "order_id": order_id,
                        "role": row["role"],
                        "code": "baseline_assignment_corrected",
                        "assignment_id": row["assignment_id"],
                    }
                )
                continue
            final_workers[row["role"]] = row["new_worker_id"]

            if not row["swapped"]:
                continue

            # An absent worker must not take over a post.
            if _worker_absent_during(
                absences, row["new_worker_id"], row["start_min"], row["end_min"]
            ):
                violations.append(
                    {
                        "order_id": order_id,
                        "role": row["role"],
                        "code": "worker_absent",
                        "worker_id": row["new_worker_id"],
                    }
                )

            # No collision with current dispatch *outside the batch*.  The
            # batch's own baseline assignments are released by this very
            # publish, so they are obstacles for nobody in the plan.
            outside = conn.execute(
                f"""
                SELECT av.*, a.order_id AS other_order_id
                FROM assignment_versions av
                JOIN assignments a ON a.id = av.assignment_id
                WHERE av.worker_id = ?
                  AND av.superseded_by IS NULL
                  AND av.start_min < ?
                  AND av.end_min > ?
                  AND a.order_id NOT IN ({batch_placeholders})
                """,
                (
                    row["new_worker_id"],
                    row["end_min"],
                    row["start_min"],
                    *batch_order_ids,
                ),
            ).fetchall()
            if outside:
                violations.append(
                    {
                        "order_id": order_id,
                        "role": row["role"],
                        "code": "worker_dispatch_overlap",
                        "worker_id": row["new_worker_id"],
                        "other_order_ids": sorted(
                            {item["other_order_id"] for item in outside}
                        ),
                    }
                )

            held = reservation_overlaps(
                conn,
                row["new_worker_id"],
                row["start_min"],
                row["end_min"],
                exclude_plan_id=plan_id,
            )
            if held:
                violations.append(
                    {
                        "order_id": order_id,
                        "role": row["role"],
                        "code": "reservation_overlap",
                        "worker_id": row["new_worker_id"],
                        "other_plan_ids": sorted({item["plan_id"] for item in held}),
                    }
                )

        if "primary" in final_workers and "review" in final_workers:
            if final_workers["primary"] == final_workers["review"]:
                violations.append(
                    {"order_id": order_id, "code": "same_worker_both_roles"}
                )

    # Within the plan one worker's takeover intervals must stay disjoint.
    by_worker: dict[int, list[sqlite3.Row]] = {}
    for row in swap_rows:
        if row["swapped"]:
            by_worker.setdefault(row["new_worker_id"], []).append(row)
    for worker_id, rows in by_worker.items():
        ordered = sorted(rows, key=lambda item: (item["start_min"], item["end_min"]))
        for earlier, later in zip(ordered, ordered[1:]):
            if overlaps(
                earlier["start_min"],
                earlier["end_min"],
                later["start_min"],
                later["end_min"],
            ):
                violations.append(
                    {
                        "code": "in_plan_worker_overlap",
                        "worker_id": worker_id,
                        "order_ids": [earlier["order_id"], later["order_id"]],
                    }
                )
    return violations
