"""Evidence pinning and audit trails."""

import sqlite3

from conftest import create_order, create_worker, dispatch, report


def setup(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client, start="2026-11-02T09:00:00Z", end="2026-11-02T12:00:00Z")
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    return a, b, order, period


def test_settlement_digest_verifies(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    result = client.get(f"/settlements/{settlement['id']}/verify").json()
    assert result["valid"] is True
    assert result["recorded_digest"] == settlement["evidence"]["digest"]
    assert result["evidence_version"] == 5


def test_assignment_history_is_append_only(client):
    a, b, order, period = setup(client)
    client.patch(
        "/assignments/1",
        json={"worker_id": a, "start": "2026-11-02T09:30:00Z", "reason": "更正开始时间"},
    )
    history = client.get("/assignments/1/history").json()["history"]
    assert [row["revision_no"] for row in history] == [1, 2]
    assert history[0]["is_current"] is False
    assert history[0]["superseded_by"] == history[1]["version_id"]
    assert history[1]["is_current"] is True
    assert history[1]["reason"] == "更正开始时间"
    # The attendance history is untouched: check-in + check-out revisions.
    assert [r["revision_no"] for r in history[0]["reports"]] == [1, 2]
    assert history[0]["reports"][1]["check_out"] == "2026-11-02T12:00:00Z"


def test_attendance_history_keeps_every_revision(client):
    a, b, order, period = setup(client)
    client.patch(
        "/assignments/2/attendance",
        json={"worker_id": b, "check_out": "2026-11-02T11:00:00Z", "reason": "更正离开"},
    )
    client.patch(
        "/assignments/2/attendance",
        json={"worker_id": b, "check_in": "2026-11-02T09:15:00Z", "reason": "更正报到"},
    )
    history = client.get("/assignments/2/attendance").json()["history"]
    # check-in, check-out, then two corrections.
    assert [row["revision_no"] for row in history] == [1, 2, 3, 4]
    assert [row["is_current"] for row in history] == [False, False, False, True]
    assert history[3]["check_in"] == "2026-11-02T09:15:00Z"
    assert history[3]["check_out"] == "2026-11-02T11:00:00Z"


def test_worker_source_query_exposes_evidence_ids(client):
    a, b, order, period = setup(client)
    sources = client.get(f"/workers/{a}/sources").json()["sources"]
    assert len(sources) == 1
    source = sources[0]
    assert source["assignment_version_id"] == 1
    assert source["attendance_version_id"] == 2
    assert source["minutes"] == 180
    assert source["amount_cents"] == 180 * 60


def test_period_preview_lists_unpaid_minutes(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client, start="2026-11-02T09:00:00Z", end="2026-11-02T12:00:00Z")
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T10:00:00Z")
    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]

    preview = client.get(f"/workers/{a}/periods/{period}/preview").json()
    assert preview["total_minutes"] == 60
    assert preview["unpaid_pending_explanation"][0]["minutes"] == 120

    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    assert settlement["total_minutes"] == 60
    assert settlement["unpaid_pending_explanation"][0]["minutes"] == 120


def test_settlement_snapshot_is_frozen_copy(client, tmp_path):
    """Even if the live evidence changes, the stored snapshot is intact."""
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    snapshot_before = settlement["evidence"]["snapshot"]

    client.patch(
        "/assignments/2/attendance",
        json={"worker_id": b, "check_in": "2026-11-02T10:00:00Z", "reason": "更正"},
    )
    after = client.get(f"/settlements/{settlement['id']}").json()
    assert after["evidence"]["snapshot"] == snapshot_before
    # Live evidence is a different version now.
    live = client.get(f"/workers/{a}/sources").json()
    assert live["sources"][0]["start"] == "2026-11-02T10:00:00Z"
    assert live["sources"][0]["attendance_version_id"] != snapshot_before[
        "attendance_versions"
    ][1]["id"]
