"""SQLite persistence, schema and transaction helpers.

All timestamps are stored as integer minute indices (minutes since the Unix
epoch, UTC).  All intervals are half-open: ``[start, end)``.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS workers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Prices are written once, at order creation, and are immutable.  An order
-- therefore always has "prices frozen before dispatch"; assignment creation
-- requires the order row to exist.
CREATE TABLE IF NOT EXISTS orders (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    customer                TEXT NOT NULL,
    start_min               INTEGER NOT NULL,
    end_min                 INTEGER NOT NULL,
    primary_price_cents     INTEGER NOT NULL CHECK (primary_price_cents >= 0),
    review_price_cents      INTEGER NOT NULL CHECK (review_price_cents >= 0),
    prices_frozen_at        TEXT NOT NULL,
    created_at              TEXT NOT NULL,
    CHECK (end_min > start_min)
);

-- Global evidence counter.  Every assignment / attendance revision bumps it
-- in the same IMMEDIATE transaction.  A settlement or adjustment stores the
-- counter value together with a self-contained snapshot of the exact version
-- rows it used.
CREATE TABLE IF NOT EXISTS evidence_state (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL
);
INSERT OR IGNORE INTO evidence_state (id, version) VALUES (1, 0);

-- A dispatch slot (one role, one order).  Its history is stored as versions.
CREATE TABLE IF NOT EXISTS assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignment_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id   INTEGER NOT NULL REFERENCES assignments(id),
    revision_no     INTEGER NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('primary', 'review')),
    worker_id       INTEGER NOT NULL REFERENCES workers(id),
    start_min       INTEGER NOT NULL,
    end_min         INTEGER NOT NULL,
    superseded_by   INTEGER REFERENCES assignment_versions(id),
    created_at      TEXT NOT NULL,
    reason          TEXT,
    CHECK (end_min > start_min),
    UNIQUE (assignment_id, revision_no)
);

-- "Current" is the version row with superseded_by IS NULL.  Uniqueness is
-- enforced inside the BEGIN IMMEDIATE correction transaction (a partial
-- unique index cannot be used because the old row must be retired and the new
-- row inserted while both briefly coexist).
CREATE INDEX IF NOT EXISTS ix_assignment_versions_worker
    ON assignment_versions (worker_id, start_min, end_min);
CREATE INDEX IF NOT EXISTS ix_assignment_versions_assignment
    ON assignment_versions (assignment_id, role);
CREATE INDEX IF NOT EXISTS ix_assignment_versions_current
    ON assignment_versions (assignment_id, superseded_by);

CREATE TABLE IF NOT EXISTS attendance_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id   INTEGER NOT NULL REFERENCES assignments(id),
    worker_id       INTEGER NOT NULL REFERENCES workers(id),
    revision_no     INTEGER NOT NULL,
    check_in_min    INTEGER NOT NULL,
    check_out_min   INTEGER,
    superseded_by   INTEGER REFERENCES attendance_versions(id),
    created_at      TEXT NOT NULL,
    reason          TEXT,
    CHECK (check_out_min IS NULL OR check_out_min > check_in_min),
    UNIQUE (assignment_id, worker_id, revision_no)
);

-- Current rows are discovered via superseded_by IS NULL inside the
-- BEGIN IMMEDIATE transaction; no partial unique index (hold and replace
-- legitimately coexist for an instant inside the same transaction).
CREATE INDEX IF NOT EXISTS ix_attendance_versions_assignment
    ON attendance_versions (assignment_id, worker_id);
CREATE INDEX IF NOT EXISTS ix_attendance_versions_current
    ON attendance_versions (assignment_id, superseded_by);

CREATE TABLE IF NOT EXISTS pay_periods (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    start_min   INTEGER NOT NULL,
    end_min     INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    CHECK (end_min > start_min)
);

CREATE TABLE IF NOT EXISTS settlements (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id           INTEGER NOT NULL REFERENCES workers(id),
    period_id           INTEGER NOT NULL REFERENCES pay_periods(id),
    status              TEXT NOT NULL DEFAULT 'settled',
    total_minutes       INTEGER NOT NULL,
    total_amount_cents  INTEGER NOT NULL,
    evidence_version    INTEGER NOT NULL,
    evidence_digest     TEXT NOT NULL,
    evidence_snapshot   TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    -- A worker's pay period may be settled at most once.  A resettlement
    -- attempt is a 409 carrying the original settlement id.
    UNIQUE (worker_id, period_id)
);

CREATE TABLE IF NOT EXISTS settlement_lines (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id       INTEGER NOT NULL REFERENCES settlements(id),
    order_id            INTEGER NOT NULL REFERENCES orders(id),
    role                TEXT NOT NULL,
    minutes             INTEGER NOT NULL,
    price_cents         INTEGER NOT NULL,
    amount_cents        INTEGER NOT NULL,
    UNIQUE (settlement_id, order_id, role)
);

CREATE TABLE IF NOT EXISTS settlement_sources (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id           INTEGER NOT NULL REFERENCES settlements(id),
    order_id                INTEGER NOT NULL REFERENCES orders(id),
    role                    TEXT NOT NULL,
    assignment_id           INTEGER NOT NULL,
    assignment_version_id   INTEGER NOT NULL REFERENCES assignment_versions(id),
    attendance_version_id   INTEGER NOT NULL REFERENCES attendance_versions(id),
    start_min               INTEGER NOT NULL,
    end_min                 INTEGER NOT NULL,
    minutes                 INTEGER NOT NULL,
    price_cents             INTEGER NOT NULL,
    amount_cents            INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_settlement_sources_settlement
    ON settlement_sources (settlement_id);

CREATE TABLE IF NOT EXISTS adjustments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id       INTEGER NOT NULL REFERENCES settlements(id),
    worker_id           INTEGER NOT NULL REFERENCES workers(id),
    period_id           INTEGER NOT NULL REFERENCES pay_periods(id),
    delta_minutes       INTEGER NOT NULL,
    delta_amount_cents  INTEGER NOT NULL,
    reason              TEXT NOT NULL,
    evidence_version    INTEGER NOT NULL,
    evidence_digest     TEXT NOT NULL,
    evidence_snapshot   TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_adjustments_settlement
    ON adjustments (settlement_id);

CREATE TABLE IF NOT EXISTS adjustment_lines (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    adjustment_id           INTEGER NOT NULL REFERENCES adjustments(id),
    order_id                INTEGER NOT NULL REFERENCES orders(id),
    role                    TEXT NOT NULL,
    new_minutes             INTEGER NOT NULL,
    new_amount_cents        INTEGER NOT NULL,
    prior_minutes           INTEGER NOT NULL,
    prior_amount_cents      INTEGER NOT NULL,
    delta_minutes           INTEGER NOT NULL,
    delta_amount_cents      INTEGER NOT NULL,
    UNIQUE (adjustment_id, order_id, role)
);

CREATE TABLE IF NOT EXISTS adjustment_sources (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    adjustment_id           INTEGER NOT NULL REFERENCES adjustments(id),
    order_id                INTEGER NOT NULL REFERENCES orders(id),
    role                    TEXT NOT NULL,
    assignment_id           INTEGER NOT NULL,
    assignment_version_id   INTEGER NOT NULL REFERENCES assignment_versions(id),
    attendance_version_id   INTEGER NOT NULL REFERENCES attendance_versions(id),
    start_min               INTEGER NOT NULL,
    end_min                 INTEGER NOT NULL,
    minutes                 INTEGER NOT NULL,
    price_cents             INTEGER NOT NULL,
    amount_cents            INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_adjustment_sources_adjustment
    ON adjustment_sources (adjustment_id);

-- ---------------------------------------------------------------------------
-- Absence rescue ("缺勤救单")
--
-- A rescue plan rewrites, atomically at publish time, whole-order worker
-- assignments for one batch (<= 12 orders).  Until publish the original
-- assignments stay current and usable; the only footprint of an unpublished
-- plan is a set of per-worker *reservations* created as each takeover worker
-- confirms.  Reservations block ordinary dispatch and other rescue plans from
-- occupying the same worker-minutes.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS rescue_plans (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    status              TEXT NOT NULL CHECK (status IN
                            ('open', 'confirmed', 'published',
                             'withdrawn', 'rejected', 'invalid')),
    -- Canonical JSON of the request plus the computed solution, kept for audit.
    plan_snapshot       TEXT NOT NULL,
    invalidated_reason  TEXT,
    created_at          TEXT NOT NULL,
    confirmed_at        TEXT,
    published_at        TEXT,
    finalized_at        TEXT
);

CREATE TABLE IF NOT EXISTS rescue_plan_absences (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES rescue_plans(id),
    worker_id   INTEGER NOT NULL,
    start_min   INTEGER NOT NULL,
    end_min     INTEGER NOT NULL,
    CHECK (end_min > start_min)
);

CREATE INDEX IF NOT EXISTS ix_rescue_plan_absences_plan
    ON rescue_plan_absences (plan_id);

CREATE TABLE IF NOT EXISTS rescue_plan_orders (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id                 INTEGER NOT NULL REFERENCES rescue_plans(id),
    order_id                INTEGER NOT NULL,
    affected                INTEGER NOT NULL,
    rescued                 INTEGER NOT NULL,
    primary_assignment_id   INTEGER NOT NULL,
    review_assignment_id    INTEGER NOT NULL,
    UNIQUE (plan_id, order_id)
);

CREATE INDEX IF NOT EXISTS ix_rescue_plan_orders_plan
    ON rescue_plan_orders (plan_id);

-- One row per order+role in the plan.  ``swapped = 0`` means the original
-- worker keeps the post; ``swapped = 1`` means ``new_worker_id`` takes over the
-- full appointment window at publish.  The baseline version is recorded so a
-- later correction can be detected when publishing.
CREATE TABLE IF NOT EXISTS rescue_plan_swaps (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id             INTEGER NOT NULL REFERENCES rescue_plans(id),
    order_id            INTEGER NOT NULL,
    role                TEXT NOT NULL CHECK (role IN ('primary', 'review')),
    assignment_id       INTEGER NOT NULL,
    baseline_version_id INTEGER NOT NULL,
    original_worker_id  INTEGER NOT NULL,
    new_worker_id       INTEGER NOT NULL,
    start_min           INTEGER NOT NULL,
    end_min             INTEGER NOT NULL,
    swapped             INTEGER NOT NULL,
    UNIQUE (plan_id, order_id, role)
);

CREATE INDEX IF NOT EXISTS ix_rescue_plan_swaps_plan
    ON rescue_plan_swaps (plan_id);
CREATE INDEX IF NOT EXISTS ix_rescue_plan_swaps_assignment
    ON rescue_plan_swaps (assignment_id);

-- One row per worker who takes over at least one new post in the plan.
-- A single decision covers every arrangement of that worker in this plan.
CREATE TABLE IF NOT EXISTS rescue_confirmations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES rescue_plans(id),
    worker_id   INTEGER NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected')),
    reason      TEXT,
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    UNIQUE (plan_id, worker_id)
);

-- Held worker-minutes of an unpublished (open/confirmed) plan.  Rows are
-- inserted when the takeover worker confirms and deleted on publish or on any
-- terminal failure, so a dead plan never leaves a reservation behind.
CREATE TABLE IF NOT EXISTS rescue_reservations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES rescue_plans(id),
    worker_id   INTEGER NOT NULL,
    order_id    INTEGER NOT NULL,
    role        TEXT NOT NULL,
    start_min   INTEGER NOT NULL,
    end_min     INTEGER NOT NULL,
    UNIQUE (plan_id, worker_id, order_id, role)
);

CREATE INDEX IF NOT EXISTS ix_rescue_reservations_worker
    ON rescue_reservations (worker_id, start_min, end_min);
CREATE INDEX IF NOT EXISTS ix_rescue_reservations_plan
    ON rescue_reservations (plan_id);

-- ---------------------------------------------------------------------------
-- Service vouchers ("服务券")
--
-- A batch is issued to one customer with a fixed quantity, a set of service
-- categories and a UTC date window ``[start_date, end_date)`` (left-closed,
-- right-open).  Orders never pin themselves to a batch: a lock records only
-- the category + quantity the order needs, and redemption picks concrete
-- batches only when it actually consumes them.  Redemption lines are
-- append-only so the recorded provenance of a historical deduction is never
-- rewritten by later locks, refunds or batch changes.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS voucher_batches (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer                    TEXT NOT NULL,
    quantity                    INTEGER NOT NULL CHECK (quantity > 0),
    categories_json             TEXT NOT NULL,
    start_date                  TEXT NOT NULL,
    end_date                    TEXT NOT NULL,
    start_min                   INTEGER NOT NULL,
    end_min                     INTEGER NOT NULL,
    status                      TEXT NOT NULL DEFAULT 'active'
                                    CHECK (status IN ('active', 'disabled')),
    disabled_at                 TEXT,
    -- Remaining (not yet redeemed) quota reclaimed by deactivation; kept for
    -- audit even though a disabled batch can never be spent again.
    disabled_remaining_quantity INTEGER,
    created_at                  TEXT NOT NULL,
    CHECK (end_min > start_min)
);

CREATE INDEX IF NOT EXISTS ix_voucher_batches_customer
    ON voucher_batches (customer, status);

-- One row per lock attempt that got recorded.  Only one row per order may be
-- in 'locked' state at a time (partial unique index); cancelled/redeemed rows
-- remain as history and let an order be locked again after a cancellation.
CREATE TABLE IF NOT EXISTS voucher_order_locks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    customer    TEXT NOT NULL,
    category    TEXT NOT NULL,
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    status      TEXT NOT NULL CHECK (status IN
                    ('locked', 'cancelled', 'redeemed', 'refunded')),
    created_at  TEXT NOT NULL,
    cancelled_at TEXT,
    redeemed_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_voucher_order_locks_active
    ON voucher_order_locks (order_id) WHERE status = 'locked';
CREATE INDEX IF NOT EXISTS ix_voucher_order_locks_customer
    ON voucher_order_locks (customer, status);
CREATE INDEX IF NOT EXISTS ix_voucher_order_locks_order
    ON voucher_order_locks (order_id, status);

-- A redemption happens once, on the order's first successful check-in.  The
-- exact batch sources are frozen in the lines below and never rearranged.
CREATE TABLE IF NOT EXISTS voucher_redemptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    lock_id     INTEGER NOT NULL REFERENCES voucher_order_locks(id),
    customer    TEXT NOT NULL,
    category    TEXT NOT NULL,
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    status      TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'refunded')),
    created_at  TEXT NOT NULL,
    refunded_at TEXT
);

CREATE TABLE IF NOT EXISTS voucher_redemption_lines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    redemption_id   INTEGER NOT NULL REFERENCES voucher_redemptions(id),
    batch_id        INTEGER NOT NULL REFERENCES voucher_batches(id),
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE (redemption_id, batch_id)
);

CREATE INDEX IF NOT EXISTS ix_voucher_redemption_lines_batch
    ON voucher_redemption_lines (batch_id);

-- At most one whole refund per redemption.  Refund lines point at the exact
-- deducted batches; ``restored`` is 0 when the batch had already been
-- deactivated (reclaimed quota must not become spendable again).
CREATE TABLE IF NOT EXISTS voucher_refunds (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    redemption_id   INTEGER NOT NULL UNIQUE REFERENCES voucher_redemptions(id),
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    customer        TEXT NOT NULL,
    category        TEXT NOT NULL,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_refund_lines (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_id           INTEGER NOT NULL REFERENCES voucher_refunds(id),
    redemption_line_id  INTEGER NOT NULL REFERENCES voucher_redemption_lines(id),
    batch_id            INTEGER NOT NULL REFERENCES voucher_batches(id),
    quantity            INTEGER NOT NULL CHECK (quantity > 0),
    restored            INTEGER NOT NULL,
    UNIQUE (refund_id, redemption_line_id)
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path),
        timeout=30.0,
        isolation_level=None,  # transactions are explicit
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path: str | Path) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def immediate(conn: sqlite3.Connection):
    """Serialise a read-modify-write unit against every other writer.

    BEGIN IMMEDIATE takes the write lock up front, so evidence corrections and
    settlements/adjustments can never interleave.  A settlement therefore sees
    one complete evidence state, and the snapshot it stores is exactly that
    state.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """Consistent multi-statement read (WAL snapshot)."""
    conn.execute("BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def evidence_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT version FROM evidence_state WHERE id = 1").fetchone()
    return int(row["version"])


def bump_evidence_version(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE evidence_state SET version = version + 1 WHERE id = 1")
    return evidence_version(conn)
