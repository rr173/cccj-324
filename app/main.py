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
from pydantic import BaseModel, Field, field_validator, model_validator

from . import calc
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
            version_id = _insert_attendance_version(
                conn,
                assignment_id,
                current["worker_id"],
                to_minute(payload.check_in),
                None,
                reason=payload.reason,
            )
            version = bump_evidence_version(conn)
        return {
            "assignment_id": assignment_id,
            "worker_id": current["worker_id"],
            "attendance_version_id": version_id,
            "check_in": payload.check_in,
            "check_out": None,
            "evidence_version": version,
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
