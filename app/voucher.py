"""Service vouchers: batches, order locks, redemption and refunds.

The rules implemented here are deliberately *demand*-oriented rather than
batch-oriented.  Locking an order never pins it to a particular batch; it only
adds the order's demand to the customer's outstanding demand.  A lock succeeds
exactly when all outstanding demand can be covered by the customer's
unredeemed vouchers (a bipartite max-flow feasibility check), which is what
makes "an earlier order must not make a later, satisfiable order fail" true.

Redemption is the only moment vouchers are actually consumed.  The source
batches are chosen from a feasible allocation for *all* still-locked orders,
so recording one order's sources can never strand another locked order.  The
recorded source lines are append-only and are never rearranged by later locks,
redemptions, deactivations or refunds.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone

from .errors import ConflictError, ValidationError
from .timeutil import parse_ts

# ---------------------------------------------------------------------------
# small helpers


def category_key(value) -> str:
    return str(value).strip()


def normalise_categories(values) -> list:
    """Normalise a category or list of categories, preserving their values."""
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        values = [values]
    result: list = []
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple, set)):
            raise ValidationError("服务类别必须是字符串或数字")
        item = value.strip() if isinstance(value, str) else value
        if isinstance(item, str) and not item:
            continue
        key = category_key(item)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def parse_utc_date(value) -> date:
    """Parse a date (or an ISO timestamp) as a UTC calendar date."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    try:
        return parse_ts(text).date()
    except ValueError as exc:
        raise ValidationError(f"无效的日期: {value!r}") from exc


def order_start_date(order: sqlite3.Row) -> date:
    return datetime.fromtimestamp(
        int(order["start_min"]) * 60, tz=timezone.utc
    ).date()


def categories_of(row: sqlite3.Row) -> list:
    try:
        value = json.loads(row["categories_json"])
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def batch_supports(row: sqlite3.Row, category, day: date) -> bool:
    if not (row["start_date"] <= day.isoformat() < row["end_date"]):
        return False
    wanted = category_key(category)
    return any(category_key(item) == wanted for item in categories_of(row))


# ---------------------------------------------------------------------------
# availability


def _active_redeemed_by_batch(conn: sqlite3.Connection, customer: str | None = None):
    sql = """
        SELECT rl.batch_id, COALESCE(SUM(rl.quantity), 0) AS quantity
        FROM voucher_redemption_lines rl
        JOIN voucher_redemptions r ON r.id = rl.redemption_id
        WHERE r.status = 'active'
    """
    params: list = []
    if customer is not None:
        sql += " AND r.customer = ?"
        params.append(customer)
    sql += " GROUP BY rl.batch_id"
    return {
        int(row["batch_id"]): int(row["quantity"])
        for row in conn.execute(sql, params).fetchall()
    }


def batch_redeemed_quantity(conn: sqlite3.Connection, batch_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(rl.quantity), 0) AS quantity
        FROM voucher_redemption_lines rl
        JOIN voucher_redemptions r ON r.id = rl.redemption_id
        WHERE r.status = 'active' AND rl.batch_id = ?
        """,
        (batch_id,),
    ).fetchone()
    return int(row["quantity"])


def batch_available_quantity(conn: sqlite3.Connection, batch: sqlite3.Row) -> int:
    if batch["status"] != "active":
        return 0
    return max(0, int(batch["quantity"]) - batch_redeemed_quantity(conn, batch["id"]))


# ---------------------------------------------------------------------------
# outstanding demand and feasibility


def active_lock_rows(conn: sqlite3.Connection, customer: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT l.*, o.start_min AS order_start_min, o.customer AS order_customer
        FROM voucher_order_locks l
        JOIN orders o ON o.id = l.order_id
        WHERE l.status = 'locked' AND o.customer = ?
        ORDER BY l.id
        """,
        (customer,),
    ).fetchall()


def active_demands(
    conn: sqlite3.Connection,
    customer: str,
    *,
    exclude_order_id: int | None = None,
) -> list[dict]:
    demands = []
    for row in active_lock_rows(conn, customer):
        if exclude_order_id is not None and row["order_id"] == exclude_order_id:
            continue
        demands.append(
            {
                "order_id": int(row["order_id"]),
                "category": row["category"],
                "quantity": int(row["quantity"]),
                "start_min": int(row["order_start_min"]),
            }
        )
    return demands


class _Dinic:
    """Tiny integer max-flow implementation (batch sizes here are small)."""

    def __init__(self, size: int):
        self.graph: list[list[list]] = [[] for _ in range(size)]

    def add_edge(self, source: int, target: int, capacity: int) -> tuple[int, int]:
        forward = [target, int(capacity), len(self.graph[target])]
        backward = [source, 0, len(self.graph[source])]
        self.graph[source].append(forward)
        self.graph[target].append(backward)
        return source, len(self.graph[source]) - 1

    def _bfs(self, source: int, sink: int) -> list[int]:
        level = [-1] * len(self.graph)
        level[source] = 0
        queue = [source]
        while queue:
            node = queue.pop(0)
            for target, capacity, _ in self.graph[node]:
                if capacity > 0 and level[target] < 0:
                    level[target] = level[node] + 1
                    queue.append(target)
        return level

    def _dfs(self, node: int, sink: int, limit: int, level: list[int], it: list[int]) -> int:
        if node == sink:
            return limit
        while it[node] < len(self.graph[node]):
            edge = self.graph[node][it[node]]
            target, capacity, reverse = edge
            if capacity > 0 and level[target] == level[node] + 1:
                pushed = self._dfs(
                    target, sink, min(limit, capacity), level, it
                )
                if pushed:
                    edge[1] -= pushed
                    self.graph[target][reverse][1] += pushed
                    return pushed
            it[node] += 1
        return 0

    def max_flow(self, source: int, sink: int) -> int:
        total = 0
        while True:
            level = self._bfs(source, sink)
            if level[sink] < 0:
                return total
            it = [0] * len(self.graph)
            while True:
                pushed = self._dfs(source, sink, 10**18, level, it)
                if not pushed:
                    break
                total += pushed


def feasible_plan(
    conn: sqlite3.Connection,
    customer: str,
    demands: list[dict],
    *,
    exclude_batch_ids: set[int] | None = None,
) -> dict[int, list[tuple[int, int]]] | None:
    """Return an integral allocation for every demand, or ``None``.

    ``demands`` entries are ``{"order_id", "category", "quantity", "start_min"}``
    (``start_min`` optional when the order is looked up by id).  The returned
    mapping is order id -> ``[(batch_id, quantity), ...]``.
    """
    excluded = exclude_batch_ids or set()
    clean: list[dict] = []
    for demand in demands:
        quantity = int(demand["quantity"])
        if quantity <= 0:
            continue
        start_min = demand.get("start_min")
        if start_min is None:
            order = conn.execute(
                "SELECT start_min FROM orders WHERE id = ?",
                (demand["order_id"],),
            ).fetchone()
            if order is None:
                return None
            start_min = int(order["start_min"])
        day = datetime.fromtimestamp(int(start_min) * 60, tz=timezone.utc).date()
        clean.append(
            {
                "order_id": int(demand["order_id"]),
                "category": demand["category"],
                "quantity": quantity,
                "day": day,
            }
        )
    if not clean:
        return {}

    rows = conn.execute(
        """
        SELECT * FROM voucher_batches
        WHERE customer = ? AND status = 'active'
        ORDER BY id
        """,
        (customer,),
    ).fetchall()
    redeemed = _active_redeemed_by_batch(conn, customer)
    batches = []
    for row in rows:
        if int(row["id"]) in excluded:
            continue
        available = max(0, int(row["quantity"]) - redeemed.get(int(row["id"]), 0))
        if available <= 0:
            continue
        batches.append((row, available))
    if not batches:
        return None

    # Nodes: source, one per demand, one per batch, sink.
    source = 0
    order_offset = 1
    batch_offset = order_offset + len(clean)
    sink = batch_offset + len(batches)
    flow = _Dinic(sink + 1)

    total_demand = sum(item["quantity"] for item in clean)
    edge_refs: dict[tuple[int, int], tuple[int, int, int]] = {}
    for index, demand in enumerate(clean):
        node = order_offset + index
        flow.add_edge(source, node, demand["quantity"])
        for batch_index, (batch, available) in enumerate(batches):
            if not batch_supports(batch, demand["category"], demand["day"]):
                continue
            # Capacity per order->batch edge only needs to be the demand; the
            # batch->sink capacity enforces the voucher supply.
            ref = flow.add_edge(node, batch_offset + batch_index, demand["quantity"])
            edge_refs[(demand["order_id"], int(batch["id"]))] = (
                ref[0],
                ref[1],
                demand["quantity"],
            )
    for batch_index, (_, available) in enumerate(batches):
        flow.add_edge(batch_offset + batch_index, sink, available)

    if flow.max_flow(source, sink) != total_demand:
        return None

    plan: dict[int, list[tuple[int, int]]] = {}
    for (order_id, batch_id), (node, edge_index, capacity) in edge_refs.items():
        residual = flow.graph[node][edge_index][1]
        used = capacity - residual
        if used > 0:
            plan.setdefault(order_id, []).append((batch_id, used))
    for quantities in plan.values():
        quantities.sort(key=lambda item: item[0])
    return plan


# ---------------------------------------------------------------------------
# order / attendance lookups


def get_order(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        from .errors import NotFound

        raise NotFound(f"订单 {order_id} 不存在", details={"order_id": order_id})
    return row


def order_has_reported(conn: sqlite3.Connection, order_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM attendance_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE a.order_id = ?
        LIMIT 1
        """,
        (order_id,),
    ).fetchone()
    return row is not None


def active_lock_for_order(conn: sqlite3.Connection, order_id: int):
    return conn.execute(
        """
        SELECT * FROM voucher_order_locks
        WHERE order_id = ? AND status = 'locked'
        ORDER BY id DESC LIMIT 1
        """,
        (order_id,),
    ).fetchone()


def latest_lock_for_order(conn: sqlite3.Connection, order_id: int):
    return conn.execute(
        """
        SELECT * FROM voucher_order_locks
        WHERE order_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (order_id,),
    ).fetchone()


# ---------------------------------------------------------------------------
# operations


def lock_order(
    conn: sqlite3.Connection,
    order_id: int,
    category,
    quantity: int,
) -> tuple[sqlite3.Row, bool]:
    """Lock voucher demand for an order.

    Returns ``(lock_row, idempotent)``.  A failure raises before any write, so
    already-locked quota is never disturbed.
    """
    order = get_order(conn, order_id)
    existing = active_lock_for_order(conn, order_id)
    if existing is not None:
        if (
            category_key(existing["category"]) == category_key(category)
            and int(existing["quantity"]) == int(quantity)
        ):
            return existing, True
        raise ConflictError(
            "该订单已经锁定服务券；如需修改请先取消锁定",
            details={
                "code": "voucher_already_locked",
                "order_id": order_id,
                "lock_id": existing["id"],
                "existing_category": existing["category"],
                "existing_quantity": existing["quantity"],
            },
        )

    redemption = conn.execute(
        "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
    ).fetchone()
    if redemption is not None:
        raise ConflictError(
            "该订单已经核销过服务券，不能再次锁定",
            details={
                "code": "voucher_already_redeemed",
                "order_id": order_id,
                "redemption_id": redemption["id"],
            },
        )
    if order_has_reported(conn, order_id):
        raise ConflictError(
            "订单已经报到，不能再登记服务券",
            details={"code": "voucher_order_already_reported", "order_id": order_id},
        )

    customer = order["customer"]
    demands = active_demands(conn, customer) + [
        {
            "order_id": order_id,
            "category": category,
            "quantity": int(quantity),
            "start_min": int(order["start_min"]),
        }
    ]
    plan = feasible_plan(conn, customer, demands)
    if plan is None:
        batches = conn.execute(
            "SELECT * FROM voucher_batches WHERE customer = ? ORDER BY id",
            (customer,),
        ).fetchall()
        # Distinguish "no batch even matches the category/date" from "there is
        # matching supply but not enough of it" so support can explain the 409.
        day = datetime.fromtimestamp(int(order["start_min"]) * 60, tz=timezone.utc).date()
        matching = [
            row
            for row in batches
            if row["status"] == "active" and batch_supports(row, category, day)
        ]
        reason = "insufficient_quantity" if matching else "no_matching_batch"
        raise ConflictError(
            "客户未核销的服务券不足以同时兑现该订单和全部已锁定订单",
            details={
                "code": "voucher_insufficient",
                "reason": reason,
                "order_id": order_id,
                "customer": customer,
                "category": category,
                "quantity": int(quantity),
                "order_start_date": day.isoformat(),
                "outstanding_demand": sum(int(item["quantity"]) for item in demands),
                "matching_batches": [
                    {
                        "batch_id": row["id"],
                        "available_quantity": batch_available_quantity(conn, row),
                    }
                    for row in matching
                ],
                "batches": [
                    {
                        "batch_id": row["id"],
                        "status": row["status"],
                        "quantity": row["quantity"],
                        "available_quantity": batch_available_quantity(conn, row),
                    }
                    for row in batches
                ],
            },
        )

    cursor = conn.execute(
        """
        INSERT INTO voucher_order_locks
            (order_id, customer, category, quantity, status, created_at)
        VALUES (?, ?, ?, ?, 'locked', ?)
        """,
        (order_id, customer, category, int(quantity), _now()),
    )
    row = conn.execute(
        "SELECT * FROM voucher_order_locks WHERE id = ?", (int(cursor.lastrowid),)
    ).fetchone()
    return row, False


def cancel_lock(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    lock = active_lock_for_order(conn, order_id)
    if lock is None:
        raise ConflictError(
            "该订单没有可取消的服务券锁定",
            details={"code": "voucher_lock_not_found", "order_id": order_id},
        )
    if order_has_reported(conn, order_id):
        raise ConflictError(
            "订单已经报到，服务券锁定不能取消",
            details={
                "code": "voucher_order_already_reported",
                "order_id": order_id,
                "lock_id": lock["id"],
            },
        )
    conn.execute(
        """
        UPDATE voucher_order_locks
        SET status = 'cancelled', cancelled_at = ?
        WHERE id = ? AND status = 'locked'
        """,
        (_now(), lock["id"]),
    )
    return conn.execute(
        "SELECT * FROM voucher_order_locks WHERE id = ?", (lock["id"],)
    ).fetchone()


def redeem_locked_order(conn: sqlite3.Connection, order_id: int):
    """Consume an order's voucher demand on its first successful check-in.

    Returns the redemption row (including an already-existing one, in which
    case nothing is deducted again) or ``None`` when the order is not a
    voucher order.
    """
    existing = conn.execute(
        "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
    ).fetchone()
    if existing is not None:
        return existing
    lock = active_lock_for_order(conn, order_id)
    if lock is None:
        return None
    order = get_order(conn, order_id)
    customer = order["customer"]
    demands = active_demands(conn, customer)
    plan = feasible_plan(conn, customer, demands)
    if plan is None:
        raise ConflictError(
            "当前未核销服务券无法兑现该订单和全部已锁定订单，不能核销",
            details={
                "code": "voucher_redemption_infeasible",
                "order_id": order_id,
                "lock_id": lock["id"],
                "customer": customer,
            },
        )
    lines = plan.get(order_id, [])
    if sum(quantity for _, quantity in lines) != int(lock["quantity"]):
        raise ConflictError(
            "服务券核销来源不足，不能核销",
            details={
                "code": "voucher_redemption_infeasible",
                "order_id": order_id,
                "lock_id": lock["id"],
                "expected_quantity": int(lock["quantity"]),
                "allocated_quantity": sum(quantity for _, quantity in lines),
            },
        )

    cursor = conn.execute(
        """
        INSERT INTO voucher_redemptions
            (order_id, lock_id, customer, category, quantity, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'active', ?)
        """,
        (
            order_id,
            lock["id"],
            customer,
            lock["category"],
            int(lock["quantity"]),
            _now(),
        ),
    )
    redemption_id = int(cursor.lastrowid)
    for batch_id, quantity in lines:
        conn.execute(
            """
            INSERT INTO voucher_redemption_lines
                (redemption_id, batch_id, quantity)
            VALUES (?, ?, ?)
            """,
            (redemption_id, batch_id, int(quantity)),
        )
    conn.execute(
        """
        UPDATE voucher_order_locks
        SET status = 'redeemed', redeemed_at = ?
        WHERE id = ? AND status = 'locked'
        """,
        (_now(), lock["id"]),
    )
    return conn.execute(
        "SELECT * FROM voucher_redemptions WHERE id = ?", (redemption_id,)
    ).fetchone()


def refund_redemption(conn: sqlite3.Connection, redemption_id: int) -> sqlite3.Row:
    redemption = conn.execute(
        "SELECT * FROM voucher_redemptions WHERE id = ?", (redemption_id,)
    ).fetchone()
    if redemption is None:
        from .errors import NotFound

        raise NotFound(
            f"核销记录 {redemption_id} 不存在",
            details={"redemption_id": redemption_id},
        )
    if redemption["status"] == "refunded":
        raise ConflictError(
            "该订单的核销份数已经退回，不能重复退回",
            details={
                "code": "voucher_already_refunded",
                "order_id": redemption["order_id"],
                "redemption_id": redemption_id,
            },
        )

    lines = conn.execute(
        """
        SELECT * FROM voucher_redemption_lines
        WHERE redemption_id = ? ORDER BY batch_id, id
        """,
        (redemption_id,),
    ).fetchall()
    cursor = conn.execute(
        """
        INSERT INTO voucher_refunds
            (redemption_id, order_id, customer, category, quantity, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            redemption_id,
            redemption["order_id"],
            redemption["customer"],
            redemption["category"],
            int(redemption["quantity"]),
            _now(),
        ),
    )
    refund_id = int(cursor.lastrowid)
    for line in lines:
        batch = conn.execute(
            "SELECT * FROM voucher_batches WHERE id = ?", (line["batch_id"],)
        ).fetchone()
        # A deactivated batch's remaining quota has been reclaimed.  Returning
        # previously redeemed units must not make that batch usable again.
        restored = 1 if batch is not None and batch["status"] == "active" else 0
        conn.execute(
            """
            INSERT INTO voucher_refund_lines
                (refund_id, redemption_line_id, batch_id, quantity, restored)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                refund_id,
                line["id"],
                line["batch_id"],
                int(line["quantity"]),
                restored,
            ),
        )
    conn.execute(
        """
        UPDATE voucher_redemptions
        SET status = 'refunded', refunded_at = ?
        WHERE id = ? AND status = 'active'
        """,
        (_now(), redemption_id),
    )
    conn.execute(
        """
        UPDATE voucher_order_locks
        SET status = 'refunded'
        WHERE id = ? AND status = 'redeemed'
        """,
        (redemption["lock_id"],),
    )
    return conn.execute(
        "SELECT * FROM voucher_refunds WHERE id = ?", (refund_id,)
    ).fetchone()


def disable_batch(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
    batch = conn.execute(
        "SELECT * FROM voucher_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        from .errors import NotFound

        raise NotFound(f"券批 {batch_id} 不存在", details={"batch_id": batch_id})
    if batch["status"] != "active":
        raise ConflictError(
            "该券批已经停用",
            details={"code": "voucher_batch_already_disabled", "batch_id": batch_id},
        )

    demands = active_demands(conn, batch["customer"])
    plan = feasible_plan(
        conn, batch["customer"], demands, exclude_batch_ids={int(batch_id)}
    )
    if plan is None:
        raise ConflictError(
            "停用该券批后无法兑现全部已锁定订单，不能停用",
            details={
                "code": "voucher_batch_disable_breaks_locks",
                "batch_id": batch_id,
                "customer": batch["customer"],
                "outstanding_demand": sum(item["quantity"] for item in demands),
            },
        )

    reclaimed = batch_available_quantity(conn, batch)
    conn.execute(
        """
        UPDATE voucher_batches
        SET status = 'disabled', disabled_at = ?, disabled_remaining_quantity = ?
        WHERE id = ? AND status = 'active'
        """,
        (_now(), int(reclaimed), batch_id),
    )
    return conn.execute(
        "SELECT * FROM voucher_batches WHERE id = ?", (batch_id,)
    ).fetchone()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# payload builders (kept next to the state they describe)


def lock_payload(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "lock_id": row["id"],
        "order_id": row["order_id"],
        "customer": row["customer"],
        "category": row["category"],
        "service_category": row["category"],
        "quantity": row["quantity"],
        "status": row["status"],
        "active": row["status"] == "locked",
        "locked": row["status"] == "locked",
        "created_at": row["created_at"],
        "cancelled_at": row["cancelled_at"],
        "redeemed_at": row["redeemed_at"],
    }


def redemption_line_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    batch = conn.execute(
        "SELECT * FROM voucher_batches WHERE id = ?", (row["batch_id"],)
    ).fetchone()
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "quantity": row["quantity"],
        "batch_customer": batch["customer"] if batch is not None else None,
        "batch_status": batch["status"] if batch is not None else None,
        "batch_start_date": batch["start_date"] if batch is not None else None,
        "batch_end_date": batch["end_date"] if batch is not None else None,
    }


def redemption_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    lines = conn.execute(
        """
        SELECT * FROM voucher_redemption_lines
        WHERE redemption_id = ? ORDER BY batch_id, id
        """,
        (row["id"],),
    ).fetchall()
    refund = conn.execute(
        "SELECT * FROM voucher_refunds WHERE redemption_id = ?", (row["id"],)
    ).fetchone()
    line_payloads = []
    for line in lines:
        item = redemption_line_payload(conn, line)
        item["category"] = row["category"]
        line_payloads.append(item)
    return {
        "id": row["id"],
        "redemption_id": row["id"],
        "order_id": row["order_id"],
        "lock_id": row["lock_id"],
        "customer": row["customer"],
        "category": row["category"],
        "service_category": row["category"],
        "quantity": row["quantity"],
        "redeemed_quantity": row["quantity"],
        "status": "refunded" if row["status"] == "refunded" else "redeemed",
        "active": row["status"] == "active",
        "refunded": row["status"] == "refunded",
        "lines": line_payloads,
        "sources": line_payloads,
        "refund": refund_payload(conn, refund) if refund is not None else None,
        "created_at": row["created_at"],
        "redeemed_at": row["created_at"],
        "refunded_at": row["refunded_at"],
    }


def refund_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    lines = conn.execute(
        """
        SELECT * FROM voucher_refund_lines
        WHERE refund_id = ? ORDER BY batch_id, id
        """,
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "refund_id": row["id"],
        "redemption_id": row["redemption_id"],
        "order_id": row["order_id"],
        "customer": row["customer"],
        "category": row["category"],
        "service_category": row["category"],
        "quantity": row["quantity"],
        "status": "refunded",
        "lines": [
            {
                "id": line["id"],
                "redemption_line_id": line["redemption_line_id"],
                "batch_id": line["batch_id"],
                "quantity": line["quantity"],
                "restored": bool(line["restored"]),
            }
            for line in lines
        ],
        "created_at": row["created_at"],
    }


def batch_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    redeemed = batch_redeemed_quantity(conn, int(row["id"]))
    remaining = (
        0
        if row["status"] != "active"
        else max(0, int(row["quantity"]) - redeemed)
    )
    categories = categories_of(row)
    return {
        "id": row["id"],
        "batch_id": row["id"],
        "customer": row["customer"],
        "quantity": row["quantity"],
        "total_quantity": row["quantity"],
        "count": row["quantity"],
        "categories": categories,
        "service_categories": categories,
        "category": categories[0] if categories else None,
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "valid_from": row["start_date"],
        "valid_to": row["end_date"],
        "start_min": row["start_min"],
        "end_min": row["end_min"],
        "status": row["status"],
        "active": row["status"] == "active",
        "redeemed_quantity": redeemed,
        "remaining_quantity": remaining,
        "available_quantity": remaining,
        "disabled_remaining_quantity": row["disabled_remaining_quantity"],
        "created_at": row["created_at"],
        "disabled_at": row["disabled_at"],
    }


def order_voucher_payload(conn: sqlite3.Connection, order_id: int) -> dict:
    order = get_order(conn, order_id)
    locks = conn.execute(
        "SELECT * FROM voucher_order_locks WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()
    redemption = conn.execute(
        "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
    ).fetchone()
    refund = (
        conn.execute(
            "SELECT * FROM voucher_refunds WHERE redemption_id = ?",
            (redemption["id"],),
        ).fetchone()
        if redemption is not None
        else None
    )
    current_lock = next(
        (lock for lock in reversed(locks) if lock["status"] == "locked"), None
    )
    if current_lock is not None:
        status = "locked"
    elif redemption is not None:
        status = "refunded" if redemption["status"] == "refunded" else "redeemed"
    elif locks:
        status = locks[-1]["status"]
    else:
        status = "none"
    payload = {
        "order_id": order_id,
        "customer": order["customer"],
        "status": status,
        "voucher_status": status,
        "has_voucher": status in ("locked", "redeemed"),
        "lock": lock_payload(current_lock) if current_lock is not None else None,
        "locks": [lock_payload(lock) for lock in locks],
        "lock_history": [lock_payload(lock) for lock in locks],
        "redemption": (
            redemption_payload(conn, redemption) if redemption is not None else None
        ),
        "refund": refund_payload(conn, refund) if refund is not None else None,
    }
    if current_lock is not None:
        payload.update(
            {
                "lock_id": current_lock["id"],
                "category": current_lock["category"],
                "service_category": current_lock["category"],
                "quantity": current_lock["quantity"],
            }
        )
    elif redemption is not None:
        payload.update(
            {
                "lock_id": redemption["lock_id"],
                "category": redemption["category"],
                "service_category": redemption["category"],
                "quantity": redemption["quantity"],
            }
        )
    return payload
