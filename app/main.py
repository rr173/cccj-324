"""FastAPI application: dispatch, attendance, settlement and corrections.

Error envelope: every domain failure returns
``{"error": {"code": ..., "message": ..., "details": {...}}}``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timezone
from typing import Literal, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator

from . import calc, rescue, voucher
from .db import bump_evidence_version, connect, immediate, init_db, read_snapshot
from .errors import (
    ConflictError,
    CoverageError,
    DomainError,
    NotFound,
    OverlapConflict,
    ValidationError,
)
from .timeutil import from_minute, to_minute

DEFAULT_DB = os.path.join(os.getcwd(), "data", "homecare.db")


def db_path() -> str:
    """Resolved on every call so tests/ops can point at another file via env."""
    return os.environ.get("HOMECARE_DB", DEFAULT_DB)

ROLE_LITERAL = Literal["primary", "review"]
ROLE_CN = {"primary": "主作业", "review": "复核"}


# ---------------------------------------------------------------------------
# schemas


class WorkerIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("姓名不能为空")
        return value


class OrderIn(BaseModel):
    customer: str = Field(min_length=1, max_length=200)
    start: str
    end: str
    primary_price_cents_per_minute: int = Field(ge=0)
    review_price_cents_per_minute: int = Field(ge=0)

    @field_validator("start", "end")
    @classmethod
    def _valid_ts(cls, value: str) -> str:
        to_minute(value)  # raises ValueError with a clear message
        return value

    @model_validator(mode="after")
    def _ordered(self):
        if to_minute(self.end) <= to_minute(self.start):
            raise ValueError("订单结束时间必须晚于开始时间")
        return self


class AssignmentIn(BaseModel):
    role: ROLE_LITERAL
    worker_id: int
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def _valid_ts(cls, value: str) -> str:
        to_minute(value)
        return value

    @model_validator(mode="after")
    def _ordered(self):
        if to_minute(self.end) <= to_minute(self.start):
            raise ValueError("派工结束时间必须晚于开始时间")
        return self


class DispatchIn(BaseModel):
    primary: AssignmentIn
    review: AssignmentIn

    @model_validator(mode="after")
    def _roles(self):
        if self.primary.role != "primary":
            raise ValueError("primary 字段必须是 primary 岗位")
        if self.review.role != "review":
            raise ValueError("review 字段必须是 review 岗位")
        if self.primary.worker_id == self.review.worker_id:
            raise ValueError("主作业与复核必须由不同工人承担")
        return self


class CorrectionIn(BaseModel):
    worker_id: int
    start: Optional[str] = None
    end: Optional[str] = None
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("start", "end")
    @classmethod
    def _valid_ts(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            to_minute(value)
        return value


class CheckInIn(BaseModel):
    check_in: str
    reason: Optional[str] = Field(default=None, max_length=500)

    @field_validator("check_in")
    @classmethod
    def _valid_ts(cls, value: str) -> str:
        to_minute(value)
        return value


class CheckOutIn(BaseModel):
    check_out: str
    reason: Optional[str] = Field(default=None, max_length=500)

    @field_validator("check_out")
    @classmethod
    def _valid_ts(cls, value: str) -> str:
        to_minute(value)
        return value


class AttendanceCorrectionIn(BaseModel):
    worker_id: int
    check_in: Optional[str] = None
    check_out: Optional[str] = None
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("check_in", "check_out")
    @classmethod
    def _valid_ts(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            to_minute(value)
        return value

    @model_validator(mode="after")
    def _at_least_one(self):
        if self.check_in is None and self.check_out is None:
            raise ValueError("至少提供一个更正后的报到或离开时间")
        return self


class PeriodIn(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_date <= self.start_date:
            raise ValueError("账期结束日期必须晚于开始日期（半开账期 [start, end)）")
        return self


class SettleIn(BaseModel):
    worker_id: int
    period_id: int
    # Uncovered (pending-explanation) minutes never pay out, but finance must
    # explicitly acknowledge that they exist before a period can be closed.
    acknowledge_pending_explanation: bool = False
    note: Optional[str] = Field(default=None, max_length=500)


class AdjustIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    acknowledge_pending_explanation: bool = False


# ---------------------------------------------------------------------------
# absence rescue schemas
#


class RescueAbsenceIn(BaseModel):
    worker_id: int
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def _valid_ts(cls, value: str) -> str:
        to_minute(value)
        return value

    @model_validator(mode="after")
    def _ordered(self):
        if to_minute(self.end) <= to_minute(self.start):
            raise ValueError("请假时段结束时间必须晚于开始时间")
        return self


class RescueCandidatesIn(BaseModel):
    primary: list[int] = Field(default_factory=list)
    review: list[int] = Field(default_factory=list)


class RescueOrderIn(BaseModel):
    order_id: int
    candidates: RescueCandidatesIn = Field(default_factory=RescueCandidatesIn)


class RescuePlanIn(BaseModel):
    absences: list[RescueAbsenceIn] = Field(min_length=1)
    orders: list[RescueOrderIn] = Field(min_length=1, max_length=12)
    note: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _unique_orders(self):
        ids = [entry.order_id for entry in self.orders]
        if len(set(ids)) != len(ids):
            raise ValueError("同一批救单中每个订单只能出现一次")
        return self


class RescueDecisionIn(BaseModel):
    worker_id: int
    decision: Literal["confirmed", "rejected"]
    reason: Optional[str] = Field(default=None, max_length=500)


# ---------------------------------------------------------------------------
# service voucher schemas


class VoucherBatchIn(BaseModel):
    model_config = {"populate_by_name": True}

    customer: str = Field(min_length=1, max_length=200)
    quantity: int = Field(
        gt=0, validation_alias=AliasChoices("quantity", "count", "units", "vouchers")
    )
    categories: list[str] = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "categories", "service_categories", "services", "category"
        ),
    )
    start_date: date = Field(
        validation_alias=AliasChoices(
            "start_date", "valid_from", "date_from", "start", "from_date"
        )
    )
    end_date: date = Field(
        validation_alias=AliasChoices(
            "end_date", "valid_to", "date_to", "end", "to_date"
        )
    )

    @field_validator("customer")
    @classmethod
    def _strip_customer(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("客户不能为空")
        return value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _coerce_date(cls, value):
        # Accept a plain date or an ISO timestamp; both are interpreted as the
        # UTC calendar date, matching the "UTC date, half-open" rule.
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
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"无效的日期: {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date()

    @field_validator("categories", mode="before")
    @classmethod
    def _single_category(cls, value):
        if isinstance(value, str):
            return [value]
        return value

    @field_validator("categories")
    @classmethod
    def _categories(cls, value: list[str]) -> list[str]:
        cleaned = []
        seen = set()
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError("服务类别必须是字符串")
            entry = entry.strip()
            if not entry:
                raise ValueError("服务类别不能为空")
            if entry not in seen:
                seen.add(entry)
                cleaned.append(entry)
        if not cleaned:
            raise ValueError("至少指定一个服务类别")
        return cleaned

    @model_validator(mode="after")
    def _ordered(self):
        if self.end_date <= self.start_date:
            raise ValueError(
                "券可用日期区间必须为半开区间 [start_date, end_date)，结束日期需晚于开始日期"
            )
        return self


class VoucherLockIn(BaseModel):
    model_config = {"populate_by_name": True}

    category: str = Field(
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices(
            "category", "service_category", "service", "categories"
        ),
    )
    quantity: int = Field(
        gt=0, validation_alias=AliasChoices("quantity", "count", "units", "vouchers")
    )

    @field_validator("category", mode="before")
    @classmethod
    def _one_category(cls, value):
        if isinstance(value, (list, tuple)):
            if len(value) != 1:
                raise ValueError("每张订单只能登记一个服务类别")
            value = value[0]
        return value

    @field_validator("category")
    @classmethod
    def _strip_category(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("服务类别不能为空")
        return value


class VoucherRefundIn(BaseModel):
    # A refund is always the whole redemption.  ``quantity``/``batch_ids`` are
    # accepted only so a partial request can be rejected explicitly rather
    # than silently treated as a whole refund.
    reason: Optional[str] = Field(default=None, max_length=500)
    quantity: Optional[int] = Field(default=None, gt=0)
    batch_ids: Optional[list[int]] = None


def _assert_whole_refund(conn, payload: VoucherRefundIn | None, redemption) -> None:
    if payload is None:
        return
    if payload.quantity is not None and payload.quantity != redemption["quantity"]:
        raise ConflictError(
            "服务券只能整笔退回，不支持部分退回",
            details={
                "code": "voucher_refund_must_be_full",
                "redemption_id": redemption["id"],
                "redeemed_quantity": redemption["quantity"],
                "requested_quantity": payload.quantity,
            },
        )
    if payload.batch_ids:
        actual = {
            int(row["batch_id"])
            for row in conn.execute(
                "SELECT batch_id FROM voucher_redemption_lines WHERE redemption_id = ?",
                (redemption["id"],),
            ).fetchall()
        }
        if set(payload.batch_ids) != actual:
            raise ConflictError(
                "服务券只能整笔退回，且只能退回实际扣减的批次",
                details={
                    "code": "voucher_refund_must_be_full",
                    "redemption_id": redemption["id"],
                    "deducted_batch_ids": sorted(actual),
                    "requested_batch_ids": sorted(set(payload.batch_ids)),
                },
            )



# ---------------------------------------------------------------------------
# helpers


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _date_start_min(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=timezone.utc).timestamp()) // 60


def _date_end_min(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=timezone.utc).timestamp()) // 60


def _worker_row(conn, worker_id: int) -> dict:
    row = calc.get_worker(conn, worker_id)
    return {"id": row["id"], "name": row["name"]}


def _order_row(conn, order_id: int) -> dict:
    row = calc.get_order(conn, order_id)
    return {
        "id": row["id"],
        "customer": row["customer"],
        "start": from_minute(row["start_min"]),
        "end": from_minute(row["end_min"]),
        "primary_price_cents_per_minute": row["primary_price_cents"],
        "review_price_cents_per_minute": row["review_price_cents"],
        "prices_frozen_at": row["prices_frozen_at"],
    }


def _period_row(period) -> dict:
    return {
        "id": period["id"],
        "label": period["label"],
        "start_date": period["start_date"],
        "end_date": period["end_date"],
        "start": from_minute(period["start_min"]),
        "end": from_minute(period["end_min"]),
        "start_min": period["start_min"],
        "end_min": period["end_min"],
    }


def _current_assignment_versions(
    conn, order_id: int, *, role: str | None = None
) -> list[sqlite3.Row]:
    sql = """
        SELECT av.* FROM assignment_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE a.order_id = ? AND av.superseded_by IS NULL
    """
    params: list = [order_id]
    if role is not None:
        sql += " AND av.role = ?"
        params.append(role)
    sql += " ORDER BY av.start_min, av.id"
    return conn.execute(sql, params).fetchall()


def _worker_dispatch_overlap(
    conn,
    worker_id: int,
    start: int,
    end: int,
    *,
    exclude_assignment_id: int | None = None,
) -> list[dict]:
    """A worker's *actual* minutes may not be paid twice.

    Overlapping dispatch across different orders is allowed to be recorded --
    evidence is entered by hand and may legitimately be messy -- but it is
    surfaced as a warning here and as a hard settlement block if the working
    intervals actually overlap in paid minutes.  Silently refusing the record
    would hide the very conflict finance must see.
    """
    rows = conn.execute(
        """
        SELECT av.*, a.order_id
        FROM assignment_versions av
        JOIN assignments a ON a.id = av.assignment_id
        WHERE av.worker_id = ?
          AND av.superseded_by IS NULL
          AND av.start_min < ?
          AND av.end_min > ?
          AND (? IS NULL OR av.assignment_id <> ?)
        ORDER BY av.start_min, av.id
        """,
        (worker_id, end, start, exclude_assignment_id, exclude_assignment_id),
    ).fetchall()
    overlaps = []
    for row in rows:
        overlaps.append(
            {
                "other_assignment_id": row["assignment_id"],
                "other_order_id": row["order_id"],
                "other_role": row["role"],
                "start": from_minute(max(start, row["start_min"])),
                "end": from_minute(min(end, row["end_min"])),
            }
        )
    return overlaps


def _worker_holds_other_role(
    conn,
    order_id: int,
    role: str,
    worker_id: int,
    *,
    exclude_assignment_id: int | None = None,
) -> list[dict]:
    """Both roles of one order must be held by *different* workers.

    This is stricter than "their intervals must not overlap": an order's
    primary and review posts may never be assigned to the same person, even
    at different times.
    """
    other = "review" if role == "primary" else "primary"
    conflicts = []
    for row in _current_assignment_versions(conn, order_id, role=other):
        if exclude_assignment_id is not None and row["assignment_id"] == exclude_assignment_id:
            continue
        if row["worker_id"] != worker_id:
            continue
        conflicts.append(
            {
                "other_assignment_id": row["assignment_id"],
                "role": other,
                "start": from_minute(row["start_min"]),
                "end": from_minute(row["end_min"]),
            }
        )
    return conflicts


def _same_order_role_overlap(
    conn,
    order_id: int,
    role: str,
    start: int,
    end: int,
    *,
    exclude_assignment_id: int | None = None,
) -> list[dict]:
    """Within one order+role only one worker can be dispatched per minute."""
    overlaps = []
    for row in _current_assignment_versions(conn, order_id, role=role):
        if exclude_assignment_id is not None and row["assignment_id"] == exclude_assignment_id:
            continue
        if row["start_min"] < end and row["end_min"] > start:
            overlaps.append(
                {
                    "other_assignment_id": row["assignment_id"],
                    "other_worker_id": row["worker_id"],
                    "start": from_minute(max(start, row["start_min"])),
                    "end": from_minute(min(end, row["end_min"])),
                }
            )
    return overlaps


def _current_assignment(conn, assignment_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM assignment_versions WHERE assignment_id = ? AND superseded_by IS NULL",
        (assignment_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"派工 {assignment_id} 不存在")
    return row


def _current_attendance(conn, assignment_id: int, worker_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM attendance_versions
        WHERE assignment_id = ? AND worker_id = ? AND superseded_by IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (assignment_id, worker_id),
    ).fetchone()


def _insert_assignment_version(
    conn,
    assignment_id: int,
    role: str,
    worker_id: int,
    start: int,
    end: int,
    *,
    reason: str | None = None,
) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(revision_no), 0) AS n FROM assignment_versions WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    revision = int(row["n"]) + 1
    cursor = conn.execute(
        """
        INSERT INTO assignment_versions
            (assignment_id, revision_no, role, worker_id, start_min, end_min, created_at, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (assignment_id, revision, role, worker_id, start, end, _now(), reason),
    )
    return int(cursor.lastrowid)


def _supersede_assignment(conn, current_version_id: int, new_version_id: int) -> None:
    conn.execute(
        "UPDATE assignment_versions SET superseded_by = ? WHERE id = ?",
        (new_version_id, current_version_id),
    )


def _insert_attendance_version(
    conn,
    assignment_id: int,
    worker_id: int,
    check_in: int,
    check_out: int | None,
    *,
    reason: str | None = None,
) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(revision_no), 0) AS n FROM attendance_versions
        WHERE assignment_id = ? AND worker_id = ?
        """,
        (assignment_id, worker_id),
    ).fetchone()
    revision = int(row["n"]) + 1
    cursor = conn.execute(
        """
        INSERT INTO attendance_versions
            (assignment_id, worker_id, revision_no, check_in_min, check_out_min, created_at, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (assignment_id, worker_id, revision, check_in, check_out, _now(), reason),
    )
    return int(cursor.lastrowid)


def _supersede_attendance(conn, current_version_id: int, new_version_id: int) -> None:
    conn.execute(
        "UPDATE attendance_versions SET superseded_by = ? WHERE id = ?",
        (new_version_id, current_version_id),
    )


# ---------------------------------------------------------------------------
# app


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(db_path())
    yield


app = FastAPI(
    title="家政公司内部计酬后端",
    version="1.0.0",
    description="不接工资系统；只负责有效工时、计酬、账期结算、更正与差额。",
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    return connect(db_path())


@app.exception_handler(DomainError)
async def _domain_error_handler(request: Request, exc: DomainError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    errors = []
    for error in exc.errors():
        item = {
            "loc": list(error.get("loc", ())),
            "msg": str(error.get("msg", "")),
            "type": error.get("type"),
        }
        errors.append(item)
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "请求参数不合法",
                "details": {"errors": errors},
            }
        },
    )


@app.exception_handler(Exception)
async def _unexpected_handler(request: Request, exc: Exception):  # pragma: no cover
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_error",
                "message": "内部错误",
                "details": {"type": type(exc).__name__},
            }
        },
    )


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# master data


@app.post("/workers", status_code=201)
def create_worker(payload: WorkerIn):
    conn = get_conn()
    try:
        with immediate(conn):
            cursor = conn.execute(
                "INSERT INTO workers (name, created_at) VALUES (?, ?)",
                (payload.name, _now()),
            )
        return {"id": int(cursor.lastrowid), "name": payload.name}
    finally:
        conn.close()


@app.get("/workers")
def list_workers():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT id, name FROM workers ORDER BY id").fetchall()
        return {"workers": [dict(row) for row in rows]}
    finally:
        conn.close()


@app.post("/orders", status_code=201)
def create_order(payload: OrderIn):
    conn = get_conn()
    try:
        start, end = to_minute(payload.start), to_minute(payload.end)
        with immediate(conn):
            cursor = conn.execute(
                """
                INSERT INTO orders
                    (customer, start_min, end_min, primary_price_cents,
                     review_price_cents, prices_frozen_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.customer.strip(),
                    start,
                    end,
                    payload.primary_price_cents_per_minute,
                    payload.review_price_cents_per_minute,
                    _now(),
                    _now(),
                ),
            )
            order_id = int(cursor.lastrowid)
        return _order_row(conn, order_id)
    finally:
        conn.close()


@app.get("/orders")
def list_orders():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT id FROM orders ORDER BY id").fetchall()
        return {"orders": [_order_row(conn, row["id"]) for row in rows]}
    finally:
        conn.close()


@app.get("/orders/{order_id}")
def get_order(order_id: int):
    conn = get_conn()
    try:
        calc.get_order(conn, order_id)
        return _order_row(conn, order_id)
    finally:
        conn.close()


@app.get("/orders/{order_id}/timeline")
def order_timeline(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            order = calc.get_order(conn, order_id)
            return calc.order_timeline(conn, order)
    finally:
        conn.close()


@app.get("/orders/{order_id}/workers/{worker_id}/sources")
def order_worker_sources(order_id: int, worker_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            order = calc.get_order(conn, order_id)
            sources, notes = calc.worker_sources_for_order(conn, order, worker_id)
            return {
                "order_id": order_id,
                "worker_id": worker_id,
                "sources": [calc.source_dict(s) for s in sources],
                "total_minutes": sum(s.minutes for s in sources),
                "total_amount_cents": sum(s.amount_cents for s in sources),
                "open_reports": notes,
            }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# dispatch


@app.post("/orders/{order_id}/dispatch", status_code=201)
def dispatch_order(order_id: int, payload: DispatchIn):
    conn = get_conn()
    try:
        start_p, end_p = to_minute(payload.primary.start), to_minute(payload.primary.end)
        start_r, end_r = to_minute(payload.review.start), to_minute(payload.review.end)
        with immediate(conn):
            order = calc.get_order(conn, order_id)
            calc.get_worker(conn, payload.primary.worker_id)
            calc.get_worker(conn, payload.review.worker_id)

            warnings: list[dict] = []
            for role, worker_id, start, end in (
                ("primary", payload.primary.worker_id, start_p, end_p),
                ("review", payload.review.worker_id, start_r, end_r),
            ):
                # Hard error: this order's other role is already held by the
                # same worker.  Two roles, two people -- no time gap fixes it.
                same_worker = _worker_holds_other_role(
                    conn, order_id, role, worker_id
                )
                # The two submissions of *this* dispatch could also collide.
                other = (
                    payload.review.worker_id
                    if role == "primary"
                    else payload.primary.worker_id
                )
                if other == worker_id:
                    same_worker = same_worker or [
                        {"role": "same_dispatch", "other_worker_id": other}
                    ]
                if same_worker:
                    raise ConflictError(
                        "主作业与复核必须由不同工人承担",
                        details={
                            "code": "same_worker_both_roles",
                            "worker_id": worker_id,
                            "role": role,
                            "conflicts": same_worker,
                        },
                    )
                role_overlap = _same_order_role_overlap(conn, order_id, role, start, end)
                if role_overlap:
                    raise ConflictError(
                        f"订单 {order_id} 的 {ROLE_CN[role]} 岗位在该时段已有其他派工",
                        details={
                            "code": "role_schedule_overlap",
                            "order_id": order_id,
                            "role": role,
                            "conflicts": role_overlap,
                        },
                    )
                # Soft warning: the worker is planned elsewhere at the same
                # time.  This does not pay anything by itself; it becomes a
                # settlement block only if the *actual* minutes overlap.
                cross_order = _worker_dispatch_overlap(conn, worker_id, start, end)
                if cross_order:
                    warnings.append(
                        {
                            "code": "worker_dispatch_overlap",
                            "worker_id": worker_id,
                            "role": role,
                            "message": "该工人在其他订单有重叠派工；若到场时间也重叠，结算会被阻止",
                            "overlaps": cross_order,
                        }
                    )

            # New dispatch changes the evidence an active rescue plan was
            # built on, so any such plan is retired and its holds released.
            rescue.invalidate_plans_for_order(
                conn, order_id, "order_received_new_dispatch"
            )
            # Remaining reservations (held by plans for *other* orders) still
            # block ordinary use of those worker-minutes.
            _rescue_reservation_guard(conn, payload.primary.worker_id, start_p, end_p)
            _rescue_reservation_guard(conn, payload.review.worker_id, start_r, end_r)

            created = {}
            for role, assignment in (
                ("primary", payload.primary),
                ("review", payload.review),
            ):
                cursor = conn.execute(
                    "INSERT INTO assignments (order_id, created_at) VALUES (?, ?)",
                    (order_id, _now()),
                )
                assignment_id = int(cursor.lastrowid)
                _insert_assignment_version(
                    conn,
                    assignment_id,
                    role,
                    assignment.worker_id,
                    to_minute(assignment.start),
                    to_minute(assignment.end),
                )
                created[role] = assignment_id
            bump_evidence_version(conn)

        # Coverage is a property of the plan; report it, but never pay from it.
        conn2 = get_conn()
        try:
            with read_snapshot(conn2):
                timeline = calc.order_timeline(conn2, calc.get_order(conn2, order_id))
        finally:
            conn2.close()
        return {
            "order_id": order_id,
            "assignments": created,
            "prices_frozen_at": order["prices_frozen_at"],
            "warnings": warnings,
            "coverage": {
                "effective_minutes": timeline["effective_minutes"],
                "pending_explanation_minutes": timeline[
                    "pending_explanation_minutes"
                ],
                "pending_explanation": timeline["pending_explanation"],
            },
        }
    finally:
        conn.close()


@app.get("/orders/{order_id}/assignments")
def list_assignments(order_id: int):
    conn = get_conn()
    try:
        calc.get_order(conn, order_id)
        rows = _current_assignment_versions(conn, order_id)
        result = []
        for row in rows:
            attendance = _current_attendance(conn, row["assignment_id"], row["worker_id"])
            result.append(
                {
                    "assignment_id": row["assignment_id"],
                    "version_id": row["id"],
                    "revision_no": row["revision_no"],
                    "role": row["role"],
                    "worker_id": row["worker_id"],
                    "start": from_minute(row["start_min"]),
                    "end": from_minute(row["end_min"]),
                    "attendance": (
                        {
                            "version_id": attendance["id"],
                            "revision_no": attendance["revision_no"],
                            "check_in": from_minute(attendance["check_in_min"]),
                            "check_out": (
                                from_minute(attendance["check_out_min"])
                                if attendance["check_out_min"] is not None
                                else None
                            ),
                        }
                        if attendance
                        else None
                    ),
                }
            )
        return {"order_id": order_id, "assignments": result}
    finally:
        conn.close()


@app.patch("/assignments/{assignment_id}")
def correct_assignment(assignment_id: int, payload: CorrectionIn):
    conn = get_conn()
    try:
        with immediate(conn):
            current = _current_assignment(conn, assignment_id)
            order = calc.get_order(
                conn,
                conn.execute(
                    "SELECT order_id FROM assignments WHERE id = ?", (assignment_id,)
                ).fetchone()["order_id"],
            )
            calc.get_worker(conn, payload.worker_id)
            start = (
                to_minute(payload.start)
                if payload.start is not None
                else current["start_min"]
            )
            end = to_minute(payload.end) if payload.end is not None else current["end_min"]
            if end <= start:
                raise ValidationError("派工结束时间必须晚于开始时间")

            role = current["role"]
            same_worker = _worker_holds_other_role(
                conn,
                order["id"],
                role,
                payload.worker_id,
                exclude_assignment_id=assignment_id,
            )
            if same_worker:
                raise ConflictError(
                    "更正后主作业与复核由同一工人承担，违反双岗不同人要求",
                    details={
                        "code": "same_worker_both_roles",
                        "worker_id": payload.worker_id,
                        "role": role,
                        "conflicts": same_worker,
                    },
                )
            role_overlap = _same_order_role_overlap(
                conn, order["id"], role, start, end, exclude_assignment_id=assignment_id
            )
            if role_overlap:
                raise ConflictError(
                    "更正后的派工与同订单同岗位的其他派工重叠",
                    details={
                        "code": "role_schedule_overlap",
                        "conflicts": role_overlap,
                    },
                )
            cross_order = _worker_dispatch_overlap(
                conn,
                payload.worker_id,
                start,
                end,
                exclude_assignment_id=assignment_id,
            )
            warnings = []
            if cross_order:
                warnings.append(
                    {
                        "code": "worker_dispatch_overlap",
                        "worker_id": payload.worker_id,
                        "message": "该工人在其他订单有重叠派工；若到场时间也重叠，结算会被阻止",
                        "overlaps": cross_order,
                    }
                )

            # A correction changes the evidence the rescue plan pinned; retire
            # the plan(s) for this order and release their holds first.
            rescue.invalidate_plans_for_order(
                conn, order["id"], "assignment_corrected"
            )
            # Other plans' reservations still protect their worker-minutes.
            _rescue_reservation_guard(conn, payload.worker_id, start, end)

            new_version_id = _insert_assignment_version(
                conn,
                assignment_id,
                role,
                payload.worker_id,
                start,
                end,
                reason=payload.reason,
            )
            _supersede_assignment(conn, current["id"], new_version_id)
            # A worker change invalidates the old worker's report for this
            # slot: the new worker must report against the new version.  The
            # old report is retired (self-reference) rather than deleted so
            # its history stays auditable.
            if payload.worker_id != current["worker_id"]:
                old_attendance = _current_attendance(
                    conn, assignment_id, current["worker_id"]
                )
                if old_attendance is not None:
                    conn.execute(
                        "UPDATE attendance_versions SET superseded_by = id WHERE id = ?",
                        (old_attendance["id"],),
                    )
            version = bump_evidence_version(conn)

        return {
            "assignment_id": assignment_id,
            "version_id": new_version_id,
            "role": role,
            "worker_id": payload.worker_id,
            "start": from_minute(start),
            "end": from_minute(end),
            "evidence_version": version,
            "warnings": warnings,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# attendance


@app.post("/assignments/{assignment_id}/check-in", status_code=201)
def check_in(assignment_id: int, payload: CheckInIn):
    conn = get_conn()
    try:
        with immediate(conn):
            current = _current_assignment(conn, assignment_id)
            existing = _current_attendance(conn, assignment_id, current["worker_id"])
            if existing is not None:
                raise ConflictError(
                    "该派工已报到；如需修改请使用更正接口",
                    details={
                        "code": "already_checked_in",
                        "attendance_version_id": existing["id"],
                    },
                )
            # Attendance evidence means the appointment has started: any active
            # rescue plan for this order can no longer execute.
            order_id = conn.execute(
                "SELECT order_id FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()["order_id"]
            rescue.invalidate_plans_for_order(conn, order_id, "attendance_reported")
            version_id = _insert_attendance_version(
                conn,
                assignment_id,
                current["worker_id"],
                to_minute(payload.check_in),
                None,
                reason=payload.reason,
            )
            # First successful check-in of a voucher order consumes the whole
            # order's quota.  Redemption and check-in share one IMMEDIATE
            # transaction, so a failure leaves no partial attendance either;
            # retries return the already-recorded redemption unchanged.
            voucher_redemption = voucher.redeem_locked_order(conn, order_id)
            version = bump_evidence_version(conn)
        return {
            "assignment_id": assignment_id,
            "worker_id": current["worker_id"],
            "attendance_version_id": version_id,
            "check_in": payload.check_in,
            "check_out": None,
            "evidence_version": version,
            "voucher_redemption": (
                voucher.redemption_payload(conn, voucher_redemption)
                if voucher_redemption is not None
                else None
            ),
        }
    finally:
        conn.close()


@app.post("/assignments/{assignment_id}/check-out")
def check_out(assignment_id: int, payload: CheckOutIn):
    conn = get_conn()
    try:
        with immediate(conn):
            current = _current_assignment(conn, assignment_id)
            existing = _current_attendance(conn, assignment_id, current["worker_id"])
            if existing is None:
                raise ConflictError(
                    "该派工尚未报到，不能离开",
                    details={"code": "not_checked_in"},
                )
            if existing["check_out_min"] is not None:
                raise ConflictError(
                    "该派工已离开；如需修改请使用更正接口",
                    details={
                        "code": "already_checked_out",
                        "attendance_version_id": existing["id"],
                    },
                )
            outcome = to_minute(payload.check_out)
            if outcome <= existing["check_in_min"]:
                raise ValidationError("离开时间必须晚于报到时间")
            order_id = conn.execute(
                "SELECT order_id FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()["order_id"]
            rescue.invalidate_plans_for_order(conn, order_id, "attendance_reported")
            version_id = _insert_attendance_version(
                conn,
                assignment_id,
                current["worker_id"],
                existing["check_in_min"],
                outcome,
                reason=payload.reason,
            )
            _supersede_attendance(conn, existing["id"], version_id)
            version = bump_evidence_version(conn)
        return {
            "assignment_id": assignment_id,
            "worker_id": current["worker_id"],
            "attendance_version_id": version_id,
            "check_in": from_minute(existing["check_in_min"]),
            "check_out": from_minute(outcome),
            "evidence_version": version,
        }
    finally:
        conn.close()


@app.patch("/assignments/{assignment_id}/attendance")
def correct_attendance(assignment_id: int, payload: AttendanceCorrectionIn):
    conn = get_conn()
    try:
        with immediate(conn):
            current = _current_assignment(conn, assignment_id)
            if payload.worker_id != current["worker_id"]:
                raise ValidationError(
                    "只能更正该派工当前工人的报到记录",
                    details={"expected_worker_id": current["worker_id"]},
                )
            existing = _current_attendance(conn, assignment_id, payload.worker_id)
            if existing is None:
                raise NotFound("该派工尚无报到记录，请先报到")

            check_in = (
                to_minute(payload.check_in)
                if payload.check_in is not None
                else existing["check_in_min"]
            )
            if payload.check_out is not None:
                check_out = to_minute(payload.check_out)
            else:
                check_out = existing["check_out_min"]
            if check_out is not None and check_out <= check_in:
                raise ValidationError("离开时间必须晚于报到时间")

            order_id = conn.execute(
                "SELECT order_id FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()["order_id"]
            rescue.invalidate_plans_for_order(conn, order_id, "attendance_corrected")
            version_id = _insert_attendance_version(
                conn,
                assignment_id,
                payload.worker_id,
                check_in,
                check_out,
                reason=payload.reason,
            )
            _supersede_attendance(conn, existing["id"], version_id)
            version = bump_evidence_version(conn)
        return {
            "assignment_id": assignment_id,
            "worker_id": payload.worker_id,
            "attendance_version_id": version_id,
            "check_in": from_minute(check_in),
            "check_out": from_minute(check_out) if check_out is not None else None,
            "evidence_version": version,
        }
    finally:
        conn.close()


@app.get("/assignments/{assignment_id}/attendance")
def attendance_history(assignment_id: int):
    conn = get_conn()
    try:
        _current_assignment(conn, assignment_id)
        rows = conn.execute(
            "SELECT * FROM attendance_versions WHERE assignment_id = ? ORDER BY id",
            (assignment_id,),
        ).fetchall()
        return {
            "assignment_id": assignment_id,
            "history": [
                {
                    "version_id": row["id"],
                    "worker_id": row["worker_id"],
                    "revision_no": row["revision_no"],
                    "check_in": from_minute(row["check_in_min"]),
                    "check_out": (
                        from_minute(row["check_out_min"])
                        if row["check_out_min"] is not None
                        else None
                    ),
                    "superseded_by": row["superseded_by"],
                    "is_current": row["superseded_by"] is None,
                    "reason": row["reason"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# pay periods


@app.post("/periods", status_code=201)
def create_period(payload: PeriodIn):
    conn = get_conn()
    try:
        start_min = _date_start_min(payload.start_date)
        end_min = _date_start_min(payload.end_date)
        with immediate(conn):
            existing = conn.execute("SELECT * FROM pay_periods ORDER BY id").fetchall()
            conflicts = [
                _period_row(row)
                for row in existing
                if row["start_min"] < end_min and row["end_min"] > start_min
            ]
            if conflicts:
                raise ConflictError(
                    "账期不能重叠",
                    details={"code": "period_overlap", "conflicts": conflicts},
                )
            cursor = conn.execute(
                """
                INSERT INTO pay_periods
                    (label, start_date, end_date, start_min, end_min, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.label.strip(),
                    payload.start_date.isoformat(),
                    payload.end_date.isoformat(),
                    start_min,
                    end_min,
                    _now(),
                ),
            )
            period_id = int(cursor.lastrowid)
        return _period_row(calc.get_period(conn, period_id))
    finally:
        conn.close()


@app.get("/periods")
def list_periods():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM pay_periods ORDER BY start_min, id").fetchall()
        return {"periods": [_period_row(row) for row in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# preview / settlement


@app.get("/workers/{worker_id}/periods/{period_id}/preview")
def preview_period(worker_id: int, period_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            period = calc.get_period(conn, period_id)
            result = calc.compute_worker_period(conn, worker_id, period)
        for key in list(result):
            if key.startswith("_"):
                result.pop(key)
        result["blocked"] = result["has_conflict"]
        # Unpaid (pending-explanation) segments are reported so finance knows
        # exactly which minutes will be excluded and why.
        result["unpaid_pending_explanation"] = result["pending_explanation"]
        return result
    finally:
        conn.close()


def _settlement_payload(conn, settlement_id: int) -> dict:
    settlement = calc.get_settlement(conn, settlement_id)
    worker = calc.get_worker(conn, settlement["worker_id"])
    period = calc.get_period(conn, settlement["period_id"])
    lines = conn.execute(
        "SELECT * FROM settlement_lines WHERE settlement_id = ? ORDER BY order_id, role",
        (settlement_id,),
    ).fetchall()
    sources = conn.execute(
        "SELECT * FROM settlement_sources WHERE settlement_id = ? ORDER BY start_min, order_id, role",
        (settlement_id,),
    ).fetchall()
    adjustments = conn.execute(
        "SELECT * FROM adjustments WHERE settlement_id = ? ORDER BY id",
        (settlement_id,),
    ).fetchall()
    return {
        "id": settlement["id"],
        "worker": {"id": worker["id"], "name": worker["name"]},
        "period": _period_row(period),
        "status": settlement["status"],
        "total_minutes": settlement["total_minutes"],
        "total_amount_cents": settlement["total_amount_cents"],
        "evidence": {
            "version": settlement["evidence_version"],
            "digest": settlement["evidence_digest"],
            "snapshot": _loads(settlement["evidence_snapshot"]),
        },
        "lines": [
            {
                "order_id": row["order_id"],
                "role": row["role"],
                "minutes": row["minutes"],
                "price_cents_per_minute": row["price_cents"],
                "amount_cents": row["amount_cents"],
            }
            for row in lines
        ],
        "sources": [
            {
                "order_id": row["order_id"],
                "role": row["role"],
                "assignment_id": row["assignment_id"],
                "assignment_version_id": row["assignment_version_id"],
                "attendance_version_id": row["attendance_version_id"],
                "start": from_minute(row["start_min"]),
                "end": from_minute(row["end_min"]),
                "start_min": row["start_min"],
                "end_min": row["end_min"],
                "minutes": row["minutes"],
                "price_cents_per_minute": row["price_cents"],
                "amount_cents": row["amount_cents"],
            }
            for row in sources
        ],
        "adjustments": [_adjustment_summary(conn, row) for row in adjustments],
        "adjustment_total_cents": sum(row["delta_amount_cents"] for row in adjustments),
        "unpaid_pending_explanation": _loads(settlement["evidence_snapshot"])[
            "computed"
        ].get("pending_explanation", []),
        "created_at": settlement["created_at"],
    }


def _loads(text: str):
    return json.loads(text)


def _adjustment_summary(conn, row) -> dict:
    lines = conn.execute(
        "SELECT * FROM adjustment_lines WHERE adjustment_id = ? ORDER BY order_id, role",
        (row["id"],),
    ).fetchall()
    sources = conn.execute(
        "SELECT * FROM adjustment_sources WHERE adjustment_id = ? ORDER BY start_min, order_id, role",
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "settlement_id": row["settlement_id"],
        "worker_id": row["worker_id"],
        "period_id": row["period_id"],
        "delta_minutes": row["delta_minutes"],
        "delta_amount_cents": row["delta_amount_cents"],
        "reason": row["reason"],
        "evidence": {
            "version": row["evidence_version"],
            "digest": row["evidence_digest"],
            "snapshot": _loads(row["evidence_snapshot"]),
        },
        "lines": [
            {
                "order_id": line["order_id"],
                "role": line["role"],
                "prior_minutes": line["prior_minutes"],
                "prior_amount_cents": line["prior_amount_cents"],
                "new_minutes": line["new_minutes"],
                "new_amount_cents": line["new_amount_cents"],
                "delta_minutes": line["delta_minutes"],
                "delta_amount_cents": line["delta_amount_cents"],
            }
            for line in lines
        ],
        "sources": [
            {
                "order_id": source["order_id"],
                "role": source["role"],
                "assignment_version_id": source["assignment_version_id"],
                "attendance_version_id": source["attendance_version_id"],
                "start": from_minute(source["start_min"]),
                "end": from_minute(source["end_min"]),
                "minutes": source["minutes"],
                "price_cents_per_minute": source["price_cents"],
                "amount_cents": source["amount_cents"],
            }
            for source in sources
        ],
        "created_at": row["created_at"],
    }


def _settlement_order_ids(conn, settlement_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT DISTINCT order_id FROM settlement_lines WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchall()
    return [row["order_id"] for row in rows]


def _coverage_check(conn, order_ids: list[int]) -> list[dict]:
    """Return pending-explanation segments (informational, not blocking)."""
    pending = []
    for order_id in order_ids:
        order = calc.get_order(conn, order_id)
        timeline = calc.order_timeline(conn, order)
        for segment in timeline["pending_explanation"]:
            pending.append({"order_id": order_id, **segment})
    return pending


@app.post("/settlements", status_code=201)
def create_settlement(payload: SettleIn):
    conn = get_conn()
    try:
        with immediate(conn):
            period = calc.get_period(conn, payload.period_id)
            calc.get_worker(conn, payload.worker_id)

            existing = conn.execute(
                "SELECT * FROM settlements WHERE worker_id = ? AND period_id = ?",
                (payload.worker_id, payload.period_id),
            ).fetchone()
            if existing is not None:
                raise ConflictError(
                    "该工人该账期已结算；更正请登记差额调整，金额不会改写",
                    details={
                        "code": "period_already_settled",
                        "settlement_id": existing["id"],
                        "evidence_version": existing["evidence_version"],
                    },
                )

            computation = calc.compute_worker_period(conn, payload.worker_id, period)
            if computation["has_conflict"]:
                raise OverlapConflict(
                    "同一工人的计酬来源存在重叠，阻止本期结算",
                    details={
                        "code": "worker_time_overlap",
                        "worker_id": payload.worker_id,
                        "period_id": payload.period_id,
                        "conflicts": computation["conflicts"],
                    },
                )
            if computation["total_minutes"] <= 0:
                raise CoverageError(
                    "该账期没有可计酬的有效分钟（双岗未同时在场或未报到）",
                    details={
                        "code": "no_payable_minutes",
                        "worker_id": payload.worker_id,
                        "period_id": payload.period_id,
                        "pending_explanation": _coverage_check(
                            conn, computation["_orders"]
                        ),
                        "open_reports": computation["open_reports"],
                    },
                )

            snapshot, snapshot_digest = calc.build_settlement_snapshot(
                conn,
                payload.worker_id,
                period,
                computation,
                note=payload.note,
                acknowledged_pending=payload.acknowledge_pending_explanation,
            )
            version = snapshot["evidence_version"]
            cursor = conn.execute(
                """
                INSERT INTO settlements
                    (worker_id, period_id, status, total_minutes, total_amount_cents,
                     evidence_version, evidence_digest, evidence_snapshot, created_at)
                VALUES (?, ?, 'settled', ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.worker_id,
                    payload.period_id,
                    computation["total_minutes"],
                    computation["total_amount_cents"],
                    version,
                    snapshot_digest,
                    calc.canonical_json(snapshot),
                    _now(),
                ),
            )
            settlement_id = int(cursor.lastrowid)
            for line in computation["lines"]:
                conn.execute(
                    """
                    INSERT INTO settlement_lines
                        (settlement_id, order_id, role, minutes, price_cents, amount_cents)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        settlement_id,
                        line["order_id"],
                        line["role"],
                        line["minutes"],
                        line["price_cents_per_minute"],
                        line["amount_cents"],
                    ),
                )
            for source in computation["_sources"]:
                conn.execute(
                    """
                    INSERT INTO settlement_sources
                        (settlement_id, order_id, role, assignment_id,
                         assignment_version_id, attendance_version_id,
                         start_min, end_min, minutes, price_cents, amount_cents)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        settlement_id,
                        source.order_id,
                        source.role,
                        source.assignment_id,
                        source.assignment_version_id,
                        source.attendance_version_id,
                        source.start,
                        source.end,
                        source.minutes,
                        source.price_cents,
                        source.amount_cents,
                    ),
                )
        return _settlement_payload(conn, settlement_id)
    finally:
        conn.close()


@app.get("/settlements")
def list_settlements(worker_id: int | None = None, period_id: int | None = None):
    conn = get_conn()
    try:
        sql = "SELECT id FROM settlements WHERE 1 = 1"
        params: list = []
        if worker_id is not None:
            sql += " AND worker_id = ?"
            params.append(worker_id)
        if period_id is not None:
            sql += " AND period_id = ?"
            params.append(period_id)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
        summaries = []
        for row in rows:
            settlement = calc.get_settlement(conn, row["id"])
            adjustments = conn.execute(
                "SELECT COALESCE(SUM(delta_amount_cents), 0) AS s FROM adjustments WHERE settlement_id = ?",
                (row["id"],),
            ).fetchone()
            summaries.append(
                {
                    "id": settlement["id"],
                    "worker_id": settlement["worker_id"],
                    "period_id": settlement["period_id"],
                    "status": settlement["status"],
                    "total_minutes": settlement["total_minutes"],
                    "total_amount_cents": settlement["total_amount_cents"],
                    "adjustment_total_cents": adjustments["s"],
                    "evidence_version": settlement["evidence_version"],
                    "evidence_digest": settlement["evidence_digest"],
                    "created_at": settlement["created_at"],
                }
            )
        return {"settlements": summaries}
    finally:
        conn.close()


@app.get("/settlements/{settlement_id}")
def get_settlement(settlement_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            return _settlement_payload(conn, settlement_id)
    finally:
        conn.close()


@app.post("/settlements/{settlement_id}/adjust", status_code=201)
def create_adjustment(settlement_id: int, payload: AdjustIn):
    conn = get_conn()
    try:
        with immediate(conn):
            settlement = calc.get_settlement(conn, settlement_id)
            period = calc.get_period(conn, settlement["period_id"])

            prior = conn.execute(
                "SELECT * FROM adjustments WHERE settlement_id = ? ORDER BY id",
                (settlement_id,),
            ).fetchall()
            prior_delta_amount = sum(row["delta_amount_cents"] for row in prior)
            prior_delta_minutes = sum(row["delta_minutes"] for row in prior)

            computation = calc.compute_worker_period(
                conn,
                settlement["worker_id"],
                period,
                extra_order_ids=_settlement_order_ids(conn, settlement_id),
            )
            if computation["has_conflict"]:
                raise OverlapConflict(
                    "同一工人的计酬来源存在重叠，阻止本次差额结算",
                    details={
                        "code": "worker_time_overlap",
                        "worker_id": settlement["worker_id"],
                        "period_id": settlement["period_id"],
                        "conflicts": computation["conflicts"],
                    },
                )

            # Only the still-outstanding difference is settled: previously
            # granted adjustments are treated as already accounted for.
            comparisons = calc.outstanding_differences(
                conn, settlement_id, computation
            )
            if not comparisons:
                raise ConflictError(
                    "该账期自上次结算/调整后没有尚未结清的差额",
                    details={
                        "code": "no_outstanding_difference",
                        "settlement_id": settlement_id,
                        "adjustment_ids": [row["id"] for row in prior],
                        "settlement_evidence_version": settlement["evidence_version"],
                    },
                )

            total_delta_minutes = sum(c["delta_minutes"] for c in comparisons)
            total_delta_amount = sum(c["delta_amount_cents"] for c in comparisons)

            snapshot, snapshot_digest = calc.build_adjustment_snapshot(
                conn,
                settlement,
                period,
                computation,
                prior,
                reason=payload.reason.strip(),
                acknowledged_pending=payload.acknowledge_pending_explanation,
            )
            version = snapshot["evidence_version"]
            cursor = conn.execute(
                """
                INSERT INTO adjustments
                    (settlement_id, worker_id, period_id, delta_minutes,
                     delta_amount_cents, reason, evidence_version,
                     evidence_digest, evidence_snapshot, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    settlement_id,
                    settlement["worker_id"],
                    settlement["period_id"],
                    total_delta_minutes,
                    total_delta_amount,
                    payload.reason.strip(),
                    version,
                    snapshot_digest,
                    calc.canonical_json(snapshot),
                    _now(),
                ),
            )
            adjustment_id = int(cursor.lastrowid)
            affected = {(c["order_id"], c["role"]) for c in comparisons}
            for comparison in comparisons:
                conn.execute(
                    """
                    INSERT INTO adjustment_lines
                        (adjustment_id, order_id, role, new_minutes, new_amount_cents,
                         prior_minutes, prior_amount_cents, delta_minutes, delta_amount_cents)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        adjustment_id,
                        comparison["order_id"],
                        comparison["role"],
                        comparison["new_minutes"],
                        comparison["new_amount_cents"],
                        comparison["prior_minutes"],
                        comparison["prior_amount_cents"],
                        comparison["delta_minutes"],
                        comparison["delta_amount_cents"],
                    ),
                )

            # Store the evidence behind the *new* values for the affected
            # order+role pairs.
            for source in computation["_sources"]:
                if (source.order_id, source.role) not in affected:
                    continue
                conn.execute(
                    """
                    INSERT INTO adjustment_sources
                        (adjustment_id, order_id, role, assignment_id,
                         assignment_version_id, attendance_version_id,
                         start_min, end_min, minutes, price_cents, amount_cents)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        adjustment_id,
                        source.order_id,
                        source.role,
                        source.assignment_id,
                        source.assignment_version_id,
                        source.attendance_version_id,
                        source.start,
                        source.end,
                        source.minutes,
                        source.price_cents,
                        source.amount_cents,
                    ),
                )

        adjustment = conn.execute(
            "SELECT * FROM adjustments WHERE id = ?", (adjustment_id,)
        ).fetchone()
        summary = _adjustment_summary(conn, adjustment)
        remaining = calc.outstanding_differences(
            conn, settlement_id, calc.compute_worker_period(conn, settlement["worker_id"], period)
        )
        return {
            "settlement_id": settlement_id,
            "adjustment": summary,
            "outstanding_after": remaining,
            "prior_adjustment_total_cents": prior_delta_amount,
            "prior_adjustment_total_minutes": prior_delta_minutes,
        }
    finally:
        conn.close()


@app.get("/assignments/{assignment_id}/history")
def assignment_history(assignment_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            _current_assignment(conn, assignment_id)
            rows = conn.execute(
                """
                SELECT av.* FROM assignment_versions av
                WHERE av.assignment_id = ?
                ORDER BY av.revision_no
                """,
                (assignment_id,),
            ).fetchall()
            history = []
            for row in rows:
                reports = conn.execute(
                    """
                    SELECT * FROM attendance_versions
                    WHERE assignment_id = ? AND worker_id = ?
                    ORDER BY revision_no
                    """,
                    (assignment_id, row["worker_id"]),
                ).fetchall()
                history.append(
                    {
                        "version_id": row["id"],
                        "revision_no": row["revision_no"],
                        "role": row["role"],
                        "worker_id": row["worker_id"],
                        "start": from_minute(row["start_min"]),
                        "end": from_minute(row["end_min"]),
                        "is_current": row["superseded_by"] is None,
                        "superseded_by": row["superseded_by"],
                        "reason": row["reason"],
                        "created_at": row["created_at"],
                        "reports": [
                            {
                                "version_id": report["id"],
                                "revision_no": report["revision_no"],
                                "check_in": from_minute(report["check_in_min"]),
                                "check_out": (
                                    from_minute(report["check_out_min"])
                                    if report["check_out_min"] is not None
                                    else None
                                ),
                                "is_current": report["superseded_by"] is None,
                                "superseded_by": report["superseded_by"],
                                "reason": report["reason"],
                                "created_at": report["created_at"],
                            }
                            for report in reports
                        ],
                    }
                )
            return {"assignment_id": assignment_id, "history": history}
    finally:
        conn.close()


@app.get("/workers/{worker_id}/sources")
def worker_sources(
    worker_id: int,
    period_id: int | None = None,
    order_id: int | None = None,
):
    """Queryable effective-minute provenance.

    Without ``period_id`` this returns the worker's current effective minutes
    per order (all time).  With ``period_id`` it is clipped to the period.
    """
    conn = get_conn()
    try:
        with read_snapshot(conn):
            calc.get_worker(conn, worker_id)
            if period_id is not None:
                period = calc.get_period(conn, period_id)
                computation = calc.compute_worker_period(conn, worker_id, period)
                if order_id is not None:
                    computation["sources"] = [
                        s for s in computation["sources"] if s["order_id"] == order_id
                    ]
                for key in list(computation):
                    if key.startswith("_"):
                        computation.pop(key)
                return computation

            if order_id is not None:
                orders = [calc.get_order(conn, order_id)]
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT a.order_id FROM assignment_versions av
                    JOIN assignments a ON a.id = av.assignment_id
                    WHERE av.worker_id = ? AND av.superseded_by IS NULL
                    ORDER BY a.order_id
                    """,
                    (worker_id,),
                ).fetchall()
                orders = [calc.get_order(conn, row["order_id"]) for row in rows]

            sources = []
            for order in orders:
                order_sources, _ = calc.worker_sources_for_order(
                    conn, order, worker_id
                )
                sources.extend(calc.source_dict(s) for s in order_sources)
            sources.sort(key=lambda s: (s["start_min"], s["order_id"], s["role"]))
            conflicts = []
            all_sources = []
            for order in orders:
                order_sources, _ = calc.worker_sources_for_order(
                    conn, order, worker_id
                )
                all_sources.extend(order_sources)
            conflicts = calc.find_conflicts(all_sources)
            return {
                "worker_id": worker_id,
                "sources": sources,
                "total_minutes": sum(s["minutes"] for s in sources),
                "total_amount_cents": sum(s["amount_cents"] for s in sources),
                "conflicts": conflicts,
                "has_conflict": bool(conflicts),
            }
    finally:
        conn.close()


@app.get("/workers/{worker_id}/conflicts")
def worker_conflicts(worker_id: int, period_id: int | None = None):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            calc.get_worker(conn, worker_id)
            if period_id is not None:
                period = calc.get_period(conn, period_id)
                result = calc.compute_worker_period(conn, worker_id, period)
                return {
                    "worker_id": worker_id,
                    "period_id": period_id,
                    "conflicts": result["conflicts"],
                    "has_conflict": result["has_conflict"],
                }
            rows = conn.execute(
                """
                SELECT DISTINCT a.order_id FROM assignment_versions av
                JOIN assignments a ON a.id = av.assignment_id
                WHERE av.worker_id = ? AND av.superseded_by IS NULL
                ORDER BY a.order_id
                """,
                (worker_id,),
            ).fetchall()
            all_sources = []
            for row in rows:
                order = calc.get_order(conn, row["order_id"])
                order_sources, _ = calc.worker_sources_for_order(
                    conn, order, worker_id
                )
                all_sources.extend(order_sources)
            conflicts = calc.find_conflicts(all_sources)
            return {
                "worker_id": worker_id,
                "conflicts": conflicts,
                "has_conflict": bool(conflicts),
            }
    finally:
        conn.close()


@app.get("/orders/{order_id}/conflicts")
def order_conflicts(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            order = calc.get_order(conn, order_id)
            timeline = calc.order_timeline(conn, order)
            return {
                "order_id": order_id,
                "conflicts": timeline["conflicts"],
                "pending_explanation": timeline["pending_explanation"],
                "has_conflict": bool(timeline["conflicts"]),
            }
    finally:
        conn.close()

@app.get("/settlements/{settlement_id}/verify")
def verify_settlement(settlement_id: int):
    """Re-hash the stored evidence snapshot and confirm the recorded digest.

    Detects any edit to a settled settlement's stored evidence; the API has no
    update path for settlements, so a mismatch means out-of-band tampering.
    """
    conn = get_conn()
    try:
        settlement = calc.get_settlement(conn, settlement_id)
        snapshot = _loads(settlement["evidence_snapshot"])
        recomputed = calc.digest(snapshot)
        return {
            "settlement_id": settlement_id,
            "recorded_digest": settlement["evidence_digest"],
            "recomputed_digest": recomputed,
            "valid": recomputed == settlement["evidence_digest"],
            "evidence_version": settlement["evidence_version"],
        }
    finally:
        conn.close()


@app.get("/settlements/{settlement_id}/adjustments")
def list_adjustments(settlement_id: int):
    conn = get_conn()
    try:
        calc.get_settlement(conn, settlement_id)
        rows = conn.execute(
            "SELECT * FROM adjustments WHERE settlement_id = ? ORDER BY id",
            (settlement_id,),
        ).fetchall()
        return {
            "settlement_id": settlement_id,
            "adjustments": [_adjustment_summary(conn, row) for row in rows],
            "adjustment_total_cents": sum(row["delta_amount_cents"] for row in rows),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# absence rescue ("缺勤救单")
#


def _rescue_reservation_guard(conn, worker_id: int, start: int, end: int) -> None:
    """Ordinary dispatch/corrections may not take reserved worker-minutes."""
    held = rescue.reservation_overlaps(conn, worker_id, start, end)
    if held:
        raise ConflictError(
            f"工人 {worker_id} 在该时段已被未发布的救单方案预留，不能再派工",
            details={
                "code": "rescue_reservation_held",
                "worker_id": worker_id,
                "conflicts": [
                    {
                        "plan_id": row["plan_id"],
                        "order_id": row["order_id"],
                        "role": row["role"],
                        "start": from_minute(max(start, row["start_min"])),
                        "end": from_minute(min(end, row["end_min"])),
                    }
                    for row in held
                ],
            },
        )


def _rescue_plan_payload(conn, plan_id: int) -> dict:
    plan = conn.execute(
        "SELECT * FROM rescue_plans WHERE id = ?", (plan_id,)
    ).fetchone()
    if plan is None:
        raise NotFound(f"救单方案 {plan_id} 不存在", details={"plan_id": plan_id})
    snapshot = _loads(plan["plan_snapshot"])

    order_rows = conn.execute(
        "SELECT * FROM rescue_plan_orders WHERE plan_id = ? ORDER BY id", (plan_id,)
    ).fetchall()
    swap_rows = conn.execute(
        "SELECT * FROM rescue_plan_swaps WHERE plan_id = ? ORDER BY id", (plan_id,)
    ).fetchall()
    swaps_by_order: dict[int, list[sqlite3.Row]] = {}
    for row in swap_rows:
        swaps_by_order.setdefault(row["order_id"], []).append(row)

    orders_out = []
    for order_row in order_rows:
        changes = []
        for row in swaps_by_order.get(order_row["order_id"], []):
            changes.append(
                {
                    "role": row["role"],
                    "assignment_id": row["assignment_id"],
                    "baseline_version_id": row["baseline_version_id"],
                    "original_worker_id": row["original_worker_id"],
                    "new_worker_id": row["new_worker_id"],
                    "start": from_minute(row["start_min"]),
                    "end": from_minute(row["end_min"]),
                    "start_min": row["start_min"],
                    "end_min": row["end_min"],
                    "swapped": bool(row["swapped"]),
                }
            )
        orders_out.append(
            {
                "order_id": order_row["order_id"],
                "affected": bool(order_row["affected"]),
                "rescued": bool(order_row["rescued"]),
                "changes": changes,
            }
        )

    confirmations = conn.execute(
        "SELECT * FROM rescue_confirmations WHERE plan_id = ? ORDER BY worker_id",
        (plan_id,),
    ).fetchall()
    reservations = conn.execute(
        "SELECT * FROM rescue_reservations WHERE plan_id = ? ORDER BY worker_id, id",
        (plan_id,),
    ).fetchall()

    unrescued_ids = [
        order_row["order_id"]
        for order_row in order_rows
        if order_row["affected"] and not order_row["rescued"]
    ]
    swapped_count = sum(1 for row in swap_rows if row["swapped"])
    return {
        "id": plan_id,
        "status": plan["status"],
        "invalidated_reason": plan["invalidated_reason"],
        "note": snapshot.get("note"),
        "absences": [
            {
                "worker_id": row["worker_id"],
                "start": from_minute(row["start_min"]),
                "end": from_minute(row["end_min"]),
                "start_min": row["start_min"],
                "end_min": row["end_min"],
            }
            for row in conn.execute(
                "SELECT * FROM rescue_plan_absences WHERE plan_id = ? ORDER BY id",
                (plan_id,),
            ).fetchall()
        ],
        "orders": orders_out,
        "rescued_order_ids": [
            order_row["order_id"]
            for order_row in order_rows
            if order_row["rescued"]
        ],
        "unrescued_orders": snapshot.get("solution", {}).get("unrescued", []),
        "unrescued_order_ids": unrescued_ids,
        "counts": {
            "orders": len(order_rows),
            "affected": sum(1 for row in order_rows if row["affected"]),
            "rescued": sum(1 for row in order_rows if row["rescued"]),
            "unrescued": len(unrescued_ids),
            "swapped_posts": swapped_count,
        },
        "confirmations": [
            {
                "worker_id": row["worker_id"],
                "status": row["status"],
                "reason": row["reason"],
                "decided_at": row["decided_at"],
            }
            for row in confirmations
        ],
        "pending_confirmation_worker_ids": [
            row["worker_id"] for row in confirmations if row["status"] == "pending"
        ],
        "reservations": [
            {
                "worker_id": row["worker_id"],
                "order_id": row["order_id"],
                "role": row["role"],
                "start": from_minute(row["start_min"]),
                "end": from_minute(row["end_min"]),
                "start_min": row["start_min"],
                "end_min": row["end_min"],
            }
            for row in reservations
        ],
        "created_at": plan["created_at"],
        "confirmed_at": plan["confirmed_at"],
        "published_at": plan["published_at"],
        "finalized_at": plan["finalized_at"],
    }


def _active_rescue_plan_or_409(conn, plan_id: int) -> sqlite3.Row:
    plan = conn.execute(
        "SELECT * FROM rescue_plans WHERE id = ?", (plan_id,)
    ).fetchone()
    if plan is None:
        raise NotFound(f"救单方案 {plan_id} 不存在", details={"plan_id": plan_id})
    if plan["status"] not in rescue.ACTIVE_STATUSES:
        raise ConflictError(
            f"救单方案当前状态为 {plan['status']}，不能执行该操作",
            details={
                "code": "rescue_plan_not_active",
                "plan_id": plan_id,
                "status": plan["status"],
            },
        )
    return plan


@app.post("/rescue-plans", status_code=201)
def create_rescue_plan(payload: RescuePlanIn):
    conn = get_conn()
    try:
        with immediate(conn):
            absences = [
                rescue.Absence(
                    item.worker_id, to_minute(item.start), to_minute(item.end)
                )
                for item in payload.absences
            ]
            order_entries = [
                {
                    "order_id": item.order_id,
                    "candidates": {
                        "primary": list(item.candidates.primary),
                        "review": list(item.candidates.review),
                    },
                }
                for item in payload.orders
            ]
            state = rescue.load_batch_state(conn, order_entries, absences)
            solution = rescue.solve(state)

            snapshot = {
                "note": payload.note,
                "request": {
                    "absences": [
                        {
                            "worker_id": item.worker_id,
                            "start": item.start,
                            "end": item.end,
                        }
                        for item in payload.absences
                    ],
                    "orders": order_entries,
                },
                "solution": solution,
            }
            cursor = conn.execute(
                """
                INSERT INTO rescue_plans (status, plan_snapshot, created_at)
                VALUES ('open', ?, ?)
                """,
                (
                    json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
                    _now(),
                ),
            )
            plan_id = int(cursor.lastrowid)

            conn.executemany(
                """
                INSERT INTO rescue_plan_absences
                    (plan_id, worker_id, start_min, end_min)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (plan_id, item.worker_id, item.start, item.end)
                    for item in absences
                ],
            )

            rescued_ids = set(solution["rescued_order_ids"])
            for order in state.orders:
                conn.execute(
                    """
                    INSERT INTO rescue_plan_orders
                        (plan_id, order_id, affected, rescued,
                         primary_assignment_id, review_assignment_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan_id,
                        order.order_id,
                        1 if order.affected else 0,
                        1 if order.order_id in rescued_ids else 0,
                        order.slots["primary"].assignment_id,
                        order.slots["review"].assignment_id,
                    ),
                )

            for change in solution["swaps"]:
                conn.execute(
                    """
                    INSERT INTO rescue_plan_swaps
                        (plan_id, order_id, role, assignment_id,
                         baseline_version_id, original_worker_id, new_worker_id,
                         start_min, end_min, swapped)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan_id,
                        change["order_id"],
                        change["role"],
                        change["assignment_id"],
                        change["baseline_version_id"],
                        change["original_worker_id"],
                        change["new_worker_id"],
                        change["start_min"],
                        change["end_min"],
                        1 if change["swapped"] else 0,
                    ),
                )

            for worker_id in solution["takeover_worker_ids"]:
                conn.execute(
                    """
                    INSERT INTO rescue_confirmations
                        (plan_id, worker_id, status, created_at)
                    VALUES (?, ?, 'pending', ?)
                    """,
                    (plan_id, worker_id, _now()),
                )
            # With no takeover workers there is nobody to confirm: the plan is
            # immediately publishable (publishing changes nothing in that case).
            if not solution["takeover_worker_ids"]:
                conn.execute(
                    """
                    UPDATE rescue_plans
                    SET status = 'confirmed', confirmed_at = ?
                    WHERE id = ?
                    """,
                    (_now(), plan_id),
                )
        return _rescue_plan_payload(conn, plan_id)
    finally:
        conn.close()


@app.post("/rescue-plans/{plan_id}/decisions")
def rescue_plan_decision(plan_id: int, payload: RescueDecisionIn):
    """A takeover worker confirms every new arrangement, or rejects them all."""
    conn = get_conn()
    try:
        with immediate(conn):
            plan = _active_rescue_plan_or_409(conn, plan_id)
            calc.get_worker(conn, payload.worker_id)
            confirmation = conn.execute(
                "SELECT * FROM rescue_confirmations WHERE plan_id = ? AND worker_id = ?",
                (plan_id, payload.worker_id),
            ).fetchone()
            if confirmation is None:
                raise NotFound(
                    f"工人 {payload.worker_id} 在方案 {plan_id} 中没有需要确认的新岗位",
                    details={
                        "code": "worker_not_in_plan",
                        "plan_id": plan_id,
                        "worker_id": payload.worker_id,
                    },
                )

            # Idempotent retries never create a second reservation or flip state.
            if confirmation["status"] == payload.decision:
                idempotent = True
            else:
                idempotent = False
                if confirmation["status"] != "pending":
                    raise ConflictError(
                        "该工人已经对本方案作出决定，不能更改",
                        details={
                            "code": "rescue_decision_locked",
                            "plan_id": plan_id,
                            "worker_id": payload.worker_id,
                            "existing_status": confirmation["status"],
                        },
                    )

                if payload.decision == "rejected":
                    conn.execute(
                        "DELETE FROM rescue_reservations WHERE plan_id = ?",
                        (plan_id,),
                    )
                    conn.execute(
                        """
                        UPDATE rescue_confirmations
                        SET status = 'rejected', reason = ?, decided_at = ?
                        WHERE id = ?
                        """,
                        (payload.reason, _now(), confirmation["id"]),
                    )
                    conn.execute(
                        """
                        UPDATE rescue_plans
                        SET status = 'rejected', finalized_at = ?
                        WHERE id = ?
                        """,
                        (_now(), plan_id),
                    )
                else:
                    my_swaps = conn.execute(
                        """
                        SELECT * FROM rescue_plan_swaps
                        WHERE plan_id = ? AND new_worker_id = ? AND swapped = 1
                        ORDER BY id
                        """,
                        (plan_id, payload.worker_id),
                    ).fetchall()
                    # Re-check every held block at decision time: another plan
                    # may have reserved overlapping minutes since planning.
                    conflicts = []
                    for swap in my_swaps:
                        held = rescue.reservation_overlaps(
                            conn,
                            payload.worker_id,
                            swap["start_min"],
                            swap["end_min"],
                            exclude_plan_id=plan_id,
                        )
                        for row in held:
                            conflicts.append(
                                {
                                    "plan_id": row["plan_id"],
                                    "order_id": row["order_id"],
                                    "role": row["role"],
                                }
                            )
                        outside = conn.execute(
                            """
                            SELECT av.*, a.order_id AS other_order_id
                            FROM assignment_versions av
                            JOIN assignments a ON a.id = av.assignment_id
                            WHERE av.worker_id = ?
                              AND av.superseded_by IS NULL
                              AND av.start_min < ?
                              AND av.end_min > ?
                              AND a.order_id NOT IN
                                  (SELECT order_id FROM rescue_plan_orders WHERE plan_id = ?)
                            """,
                            (
                                payload.worker_id,
                                swap["end_min"],
                                swap["start_min"],
                                plan_id,
                            ),
                        ).fetchall()
                        for row in outside:
                            conflicts.append(
                                {
                                    "code": "current_assignment",
                                    "order_id": row["other_order_id"],
                                    "assignment_id": row["assignment_id"],
                                }
                            )
                    if conflicts:
                        raise ConflictError(
                            "该工人的新安排与现行派工或其他救单预留重叠，确认被拒绝",
                            details={
                                "code": "rescue_reservation_overlap",
                                "plan_id": plan_id,
                                "worker_id": payload.worker_id,
                                "conflicts": conflicts,
                            },
                        )

                    for swap in my_swaps:
                        conn.execute(
                            """
                            INSERT INTO rescue_reservations
                                (plan_id, worker_id, order_id, role,
                                 start_min, end_min)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                plan_id,
                                payload.worker_id,
                                swap["order_id"],
                                swap["role"],
                                swap["start_min"],
                                swap["end_min"],
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE rescue_confirmations
                        SET status = 'confirmed', reason = ?, decided_at = ?
                        WHERE id = ?
                        """,
                        (payload.reason, _now(), confirmation["id"]),
                    )
                    pending = conn.execute(
                        """
                        SELECT COUNT(*) AS n FROM rescue_confirmations
                        WHERE plan_id = ? AND status = 'pending'
                        """,
                        (plan_id,),
                    ).fetchone()["n"]
                    if pending == 0:
                        conn.execute(
                            """
                            UPDATE rescue_plans
                            SET status = 'confirmed', confirmed_at = ?
                            WHERE id = ?
                            """,
                            (_now(), plan_id),
                        )
            body = _rescue_plan_payload(conn, plan_id)
            body["idempotent"] = idempotent
            return JSONResponse(status_code=200 if idempotent else 201, content=body)
    finally:
        conn.close()


@app.post("/rescue-plans/{plan_id}/withdraw")
def withdraw_rescue_plan(plan_id: int):
    conn = get_conn()
    try:
        with immediate(conn):
            _active_rescue_plan_or_409(conn, plan_id)
            conn.execute(
                "DELETE FROM rescue_reservations WHERE plan_id = ?", (plan_id,)
            )
            conn.execute(
                """
                UPDATE rescue_plans
                SET status = 'withdrawn', finalized_at = ?
                WHERE id = ?
                """,
                (_now(), plan_id),
            )
        return _rescue_plan_payload(conn, plan_id)
    finally:
        conn.close()


@app.post("/rescue-plans/{plan_id}/publish")
def publish_rescue_plan(plan_id: int):
    """Apply the whole batch atomically; partial application is impossible.

    Two writer transactions are used.  The first re-validates the plan and, if
    it can no longer execute, *commits* its retirement so the invalid status
    and the released reservations survive.  Only a plan that passes every
    guard reaches the second transaction, which applies the whole batch (or
    rolls back entirely on failure) -- a partial publish can never exist.
    """
    conn = get_conn()
    try:
        # First writer transaction: re-validate.  If the plan can no longer
        # execute, its retirement and reservation release are *committed*
        # before the error is raised, so no invalid plan or stale hold remains.
        guard_error: ConflictError | None = None
        with immediate(conn):
            _active_rescue_plan_or_409(conn, plan_id)
            pending = conn.execute(
                """
                SELECT COUNT(*) AS n FROM rescue_confirmations
                WHERE plan_id = ? AND status <> 'confirmed'
                """,
                (plan_id,),
            ).fetchone()["n"]
            if pending:
                raise ConflictError(
                    "尚有接手工人未确认，不能发布整批救单",
                    details={
                        "code": "rescue_plan_not_fully_confirmed",
                        "plan_id": plan_id,
                        "pending_worker_ids": [
                            row["worker_id"]
                            for row in conn.execute(
                                """
                                SELECT worker_id FROM rescue_confirmations
                                WHERE plan_id = ? AND status = 'pending'
                                ORDER BY worker_id
                                """,
                                (plan_id,),
                            ).fetchall()
                        ],
                    },
                )

            violations = rescue.plan_violations(conn, plan_id)
            if violations:
                conn.execute(
                    "DELETE FROM rescue_reservations WHERE plan_id = ?", (plan_id,)
                )
                conn.execute(
                    """
                    UPDATE rescue_plans
                    SET status = 'invalid',
                        invalidated_reason = 'publish_guard_failed',
                        finalized_at = ?
                    WHERE id = ?
                    """,
                    (_now(), plan_id),
                )
                guard_error = ConflictError(
                    "方案当前已不能完整执行，整批不生效并释放全部预留",
                    details={
                        "code": "rescue_plan_not_executable",
                        "plan_id": plan_id,
                        "violations": violations,
                    },
                )
        if guard_error is not None:
            # The retirement has been committed; now report the failure.
            raise guard_error

        # Second transaction: the plan passed every guard.  Apply the whole
        # batch under one write lock; any failure rolls back all version
        # writes together, and the plan stays publishable for a retry.
        late_error: ConflictError | None = None
        with immediate(conn):
            # Re-check status under the write lock in case another request
            # withdrew or invalidated the plan between the two transactions.
            _active_rescue_plan_or_409(conn, plan_id)
            late_violations = rescue.plan_violations(conn, plan_id)
            if late_violations:
                # Retire inside this transaction; the error is raised after
                # the commit so the retirement and reservation release survive.
                conn.execute(
                    "DELETE FROM rescue_reservations WHERE plan_id = ?", (plan_id,)
                )
                conn.execute(
                    """
                    UPDATE rescue_plans
                    SET status = 'invalid',
                        invalidated_reason = 'publish_guard_failed',
                        finalized_at = ?
                    WHERE id = ?
                    """,
                    (_now(), plan_id),
                )
                late_error = ConflictError(
                    "方案当前已不能完整执行，整批不生效并释放全部预留",
                    details={
                        "code": "rescue_plan_not_executable",
                        "plan_id": plan_id,
                        "violations": late_violations,
                    },
                )
            else:
                new_versions = []
                swap_rows = conn.execute(
                    "SELECT * FROM rescue_plan_swaps WHERE plan_id = ? ORDER BY id",
                    (plan_id,),
                ).fetchall()
                for swap in swap_rows:
                    if not swap["swapped"]:
                        continue
                    new_version_id = _insert_assignment_version(
                        conn,
                        swap["assignment_id"],
                        swap["role"],
                        swap["new_worker_id"],
                        swap["start_min"],
                        swap["end_min"],
                        reason=f"缺勤救单方案 {plan_id} 整批发布",
                    )
                    _supersede_assignment(
                        conn, swap["baseline_version_id"], new_version_id
                    )
                    new_versions.append(
                        {
                            "order_id": swap["order_id"],
                            "role": swap["role"],
                            "assignment_id": swap["assignment_id"],
                            "old_version_id": swap["baseline_version_id"],
                            "new_version_id": new_version_id,
                            "new_worker_id": swap["new_worker_id"],
                        }
                    )
                bump_evidence_version(conn)
                conn.execute(
                    "DELETE FROM rescue_reservations WHERE plan_id = ?", (plan_id,)
                )
                conn.execute(
                    """
                    UPDATE rescue_plans
                    SET status = 'published', published_at = ?, finalized_at = ?
                    WHERE id = ?
                    """,
                    (_now(), _now(), plan_id),
                )
        if late_error is not None:
            raise late_error
        body = _rescue_plan_payload(conn, plan_id)
        body["applied_assignment_versions"] = new_versions
        return body
    finally:
        conn.close()


@app.get("/rescue-plans")
def list_rescue_plans(status: Optional[str] = None):
    conn = get_conn()
    try:
        sql = "SELECT id FROM rescue_plans"
        params: list = []
        if status is not None:
            if status not in (
                "open",
                "confirmed",
                "published",
                "withdrawn",
                "rejected",
                "invalid",
            ):
                raise ValidationError(
                    "未知的救单方案状态", details={"status": status}
                )
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
        return {"plans": [_rescue_plan_payload(conn, row["id"]) for row in rows]}
    finally:
        conn.close()


@app.get("/rescue-plans/{plan_id}")
def get_rescue_plan(plan_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            return _rescue_plan_payload(conn, plan_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# service vouchers ("服务券")
#
# The rules live in app/voucher.py; these endpoints are thin wrappers that
# run every mutating operation inside BEGIN IMMEDIATE so concurrent locks,
# redemptions, deactivations and refunds can never observe a torn state.
# ---------------------------------------------------------------------------


def _voucher_batch_row(conn, batch_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM voucher_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"券批 {batch_id} 不存在", details={"batch_id": batch_id})
    return row


@app.post("/voucher-batches", status_code=201)
def create_voucher_batch(payload: VoucherBatchIn):
    conn = get_conn()
    try:
        start_min = _date_start_min(payload.start_date)
        end_min = _date_start_min(payload.end_date)
        with immediate(conn):
            cursor = conn.execute(
                """
                INSERT INTO voucher_batches
                    (customer, quantity, categories_json, start_date, end_date,
                     start_min, end_min, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    payload.customer,
                    payload.quantity,
                    json.dumps(payload.categories, ensure_ascii=False),
                    payload.start_date.isoformat(),
                    payload.end_date.isoformat(),
                    start_min,
                    end_min,
                    _now(),
                ),
            )
            batch_id = int(cursor.lastrowid)
        return voucher.batch_payload(conn, _voucher_batch_row(conn, batch_id))
    finally:
        conn.close()


@app.get("/voucher-batches")
def list_voucher_batches(customer: Optional[str] = None, status: Optional[str] = None):
    conn = get_conn()
    try:
        sql = "SELECT * FROM voucher_batches WHERE 1 = 1"
        params: list = []
        if customer is not None:
            sql += " AND customer = ?"
            params.append(customer.strip())
        if status is not None:
            if status not in ("active", "disabled"):
                raise ValidationError("未知的券批状态", details={"status": status})
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
        return {
            "batches": [voucher.batch_payload(conn, row) for row in rows],
            "voucher_batches": [voucher.batch_payload(conn, row) for row in rows],
        }
    finally:
        conn.close()


@app.get("/voucher-batches/{batch_id}")
def get_voucher_batch(batch_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            return voucher.batch_payload(conn, _voucher_batch_row(conn, batch_id))
    finally:
        conn.close()


@app.post("/voucher-batches/{batch_id}/disable")
def disable_voucher_batch(batch_id: int):
    conn = get_conn()
    try:
        with immediate(conn):
            batch = voucher.disable_batch(conn, batch_id)
            result = voucher.batch_payload(conn, batch)
        return result
    finally:
        conn.close()


@app.post("/orders/{order_id}/voucher-lock", status_code=201)
def lock_order_voucher(order_id: int, payload: VoucherLockIn):
    conn = get_conn()
    try:
        with immediate(conn):
            lock_row, idempotent = voucher.lock_order(
                conn, order_id, payload.category, payload.quantity
            )
            effective_lock = lock_row
            already_redeemed = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
            ).fetchone()
            body = {
                "order_id": order_id,
                "idempotent": idempotent,
                "lock": voucher.lock_payload(effective_lock),
                "voucher": voucher.order_voucher_payload(conn, order_id),
                "redemption": (
                    voucher.redemption_payload(conn, already_redeemed)
                    if already_redeemed is not None
                    else None
                ),
            }
        if idempotent:
            return JSONResponse(status_code=200, content=body)
        return body
    finally:
        conn.close()


def _cancel_order_voucher_lock(conn, order_id: int) -> dict:
    lock = voucher.cancel_lock(conn, order_id)
    return {
        "order_id": order_id,
        "cancelled": True,
        "lock": voucher.lock_payload(lock),
        "voucher": voucher.order_voucher_payload(conn, order_id),
    }


@app.delete("/orders/{order_id}/voucher-lock")
def cancel_order_voucher_lock(order_id: int):
    conn = get_conn()
    try:
        with immediate(conn):
            return _cancel_order_voucher_lock(conn, order_id)
    finally:
        conn.close()


@app.post("/orders/{order_id}/voucher-lock/cancel")
def cancel_order_voucher_lock_post(order_id: int):
    conn = get_conn()
    try:
        with immediate(conn):
            return _cancel_order_voucher_lock(conn, order_id)
    finally:
        conn.close()


@app.get("/orders/{order_id}/voucher")
def get_order_voucher(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            return voucher.order_voucher_payload(conn, order_id)
    finally:
        conn.close()


@app.get("/orders/{order_id}/voucher-lock")
def get_order_voucher_lock(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            voucher.get_order(conn, order_id)
            lock = voucher.active_lock_for_order(conn, order_id)
            return {
                "order_id": order_id,
                "lock": voucher.lock_payload(lock) if lock is not None else None,
                "voucher": voucher.order_voucher_payload(conn, order_id),
            }
    finally:
        conn.close()


@app.get("/orders/{order_id}/voucher-redemption")
def get_order_voucher_redemption(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            voucher.get_order(conn, order_id)
            row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"订单 {order_id} 没有服务券核销记录",
                    details={"order_id": order_id},
                )
            return voucher.redemption_payload(conn, row)
    finally:
        conn.close()


@app.get("/voucher-redemptions")
def list_voucher_redemptions(
    customer: Optional[str] = None,
    order_id: Optional[int] = None,
    status: Optional[str] = None,
):
    conn = get_conn()
    try:
        sql = "SELECT * FROM voucher_redemptions WHERE 1 = 1"
        params: list = []
        if customer is not None:
            sql += " AND customer = ?"
            params.append(customer.strip())
        if order_id is not None:
            sql += " AND order_id = ?"
            params.append(order_id)
        if status is not None:
            if status not in ("active", "refunded"):
                raise ValidationError(
                    "未知的核销状态", details={"status": status}
                )
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
        return {"redemptions": [voucher.redemption_payload(conn, row) for row in rows]}
    finally:
        conn.close()


@app.get("/voucher-redemptions/{redemption_id}")
def get_voucher_redemption(redemption_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE id = ?", (redemption_id,)
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"核销记录 {redemption_id} 不存在",
                    details={"redemption_id": redemption_id},
                )
            return voucher.redemption_payload(conn, row)
    finally:
        conn.close()


def _refund_response(conn, refund_row, redemption_row) -> dict:
    return {
        "refund": voucher.refund_payload(conn, refund_row),
        "redemption": voucher.redemption_payload(conn, redemption_row),
        "voucher": voucher.order_voucher_payload(conn, redemption_row["order_id"]),
    }


@app.post("/voucher-redemptions/{redemption_id}/refund", status_code=201)
def refund_voucher_redemption(redemption_id: int, payload: VoucherRefundIn | None = None):
    conn = get_conn()
    try:
        with immediate(conn):
            redemption_row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE id = ?", (redemption_id,)
            ).fetchone()
            if redemption_row is None:
                raise NotFound(
                    f"核销记录 {redemption_id} 不存在",
                    details={"redemption_id": redemption_id},
                )
            _assert_whole_refund(conn, payload, redemption_row)
            refund_row = voucher.refund_redemption(conn, redemption_id)
            redemption_row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE id = ?", (redemption_id,)
            ).fetchone()
            return _refund_response(conn, refund_row, redemption_row)
    finally:
        conn.close()


@app.post("/orders/{order_id}/voucher-refund", status_code=201)
def refund_order_voucher(order_id: int, payload: VoucherRefundIn | None = None):
    conn = get_conn()
    try:
        with immediate(conn):
            voucher.get_order(conn, order_id)
            row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"订单 {order_id} 没有可退回的服务券核销记录",
                    details={"order_id": order_id},
                )
            _assert_whole_refund(conn, payload, row)
            refund_row = voucher.refund_redemption(conn, int(row["id"]))
            redemption_row = conn.execute(
                "SELECT * FROM voucher_redemptions WHERE id = ?", (row["id"],)
            ).fetchone()
            return _refund_response(conn, refund_row, redemption_row)
    finally:
        conn.close()


@app.get("/orders/{order_id}/voucher-refund")
def get_order_voucher_refund(order_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            voucher.get_order(conn, order_id)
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
            if refund is None:
                raise NotFound(
                    f"订单 {order_id} 没有服务券退回记录",
                    details={"order_id": order_id},
                )
            return voucher.refund_payload(conn, refund)
    finally:
        conn.close()


@app.get("/voucher-refunds/{refund_id}")
def get_voucher_refund(refund_id: int):
    conn = get_conn()
    try:
        with read_snapshot(conn):
            row = conn.execute(
                "SELECT * FROM voucher_refunds WHERE id = ?", (refund_id,)
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"退回记录 {refund_id} 不存在",
                    details={"refund_id": refund_id},
                )
            return voucher.refund_payload(conn, row)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Route aliases
#
# The canonical routes are documented above; these spellings exist so that
# clients can talk about "locks" (plural), "deactivation" or an order-scoped
# refund without guessing.  They are hidden from the OpenAPI schema.


def _cancel_lock_by_id(conn, lock_id: int) -> dict:
    lock = conn.execute(
        "SELECT * FROM voucher_order_locks WHERE id = ?", (lock_id,)
    ).fetchone()
    if lock is None:
        raise NotFound(f"服务券锁定 {lock_id} 不存在", details={"lock_id": lock_id})
    return _cancel_order_voucher_lock(conn, lock["order_id"])


@app.post("/orders/{order_id}/voucher-locks", status_code=201, include_in_schema=False)
def lock_order_voucher_alias(order_id: int, payload: VoucherLockIn):
    return lock_order_voucher(order_id, payload)


@app.delete("/orders/{order_id}/voucher-locks", include_in_schema=False)
def cancel_order_voucher_lock_alias(order_id: int):
    return cancel_order_voucher_lock(order_id)


@app.post("/orders/{order_id}/voucher-locks/cancel", include_in_schema=False)
def cancel_order_voucher_lock_post_alias(order_id: int):
    return cancel_order_voucher_lock(order_id)


@app.post("/voucher-locks/{lock_id}/cancel", include_in_schema=False)
def cancel_voucher_lock_by_id(lock_id: int):
    conn = get_conn()
    try:
        with immediate(conn):
            return _cancel_lock_by_id(conn, lock_id)
    finally:
        conn.close()


@app.post("/voucher-batches/{batch_id}/deactivate", include_in_schema=False)
def deactivate_voucher_batch_alias(batch_id: int):
    return disable_voucher_batch(batch_id)


@app.post("/orders/{order_id}/voucher/refund", status_code=201, include_in_schema=False)
def refund_order_voucher_alias(order_id: int, payload: VoucherRefundIn | None = None):
    return refund_order_voucher(order_id, payload)


@app.get("/orders/{order_id}/voucher/refund", include_in_schema=False)
def get_order_voucher_refund_alias(order_id: int):
    return get_order_voucher_refund(order_id)


# ``/vouchers/...`` mirrors of the canonical routes (hidden aliases).


@app.post("/vouchers/batches", status_code=201, include_in_schema=False)
def vouchers_create_batch_alias(payload: VoucherBatchIn):
    return create_voucher_batch(payload)


@app.get("/vouchers/batches", include_in_schema=False)
def vouchers_list_batches_alias(
    customer: Optional[str] = None, status: Optional[str] = None
):
    return list_voucher_batches(customer, status)


@app.get("/vouchers/batches/{batch_id}", include_in_schema=False)
def vouchers_get_batch_alias(batch_id: int):
    return get_voucher_batch(batch_id)


@app.post("/vouchers/batches/{batch_id}/disable", include_in_schema=False)
def vouchers_disable_batch_alias(batch_id: int):
    return disable_voucher_batch(batch_id)


@app.post("/vouchers/batches/{batch_id}/deactivate", include_in_schema=False)
def vouchers_deactivate_batch_alias(batch_id: int):
    return disable_voucher_batch(batch_id)


@app.post("/vouchers/orders/{order_id}/lock", status_code=201, include_in_schema=False)
def vouchers_lock_order_alias(order_id: int, payload: VoucherLockIn):
    return lock_order_voucher(order_id, payload)


@app.delete("/vouchers/orders/{order_id}/lock", include_in_schema=False)
def vouchers_cancel_order_lock_alias(order_id: int):
    return cancel_order_voucher_lock(order_id)


@app.get("/vouchers/orders/{order_id}", include_in_schema=False)
def vouchers_order_alias(order_id: int):
    return get_order_voucher(order_id)


@app.get("/vouchers/redemptions", include_in_schema=False)
def vouchers_list_redemptions_alias(
    customer: Optional[str] = None,
    order_id: Optional[int] = None,
    status: Optional[str] = None,
):
    return list_voucher_redemptions(customer, order_id, status)


@app.get("/vouchers/redemptions/{redemption_id}", include_in_schema=False)
def vouchers_get_redemption_alias(redemption_id: int):
    return get_voucher_redemption(redemption_id)


@app.post(
    "/vouchers/redemptions/{redemption_id}/refund",
    status_code=201,
    include_in_schema=False,
)
def vouchers_refund_alias(
    redemption_id: int, payload: VoucherRefundIn | None = None
):
    return refund_voucher_redemption(redemption_id, payload)


@app.get("/vouchers/refunds/{refund_id}", include_in_schema=False)
def vouchers_get_refund_alias(refund_id: int):
    return get_voucher_refund(refund_id)


@app.patch("/orders/{order_id}/voucher-lock", include_in_schema=False)
def cancel_order_voucher_lock_patch_alias(order_id: int):
    return cancel_order_voucher_lock(order_id)


@app.patch("/orders/{order_id}/voucher-locks", include_in_schema=False)
def cancel_order_voucher_locks_patch_alias(order_id: int):
    return cancel_order_voucher_lock(order_id)
