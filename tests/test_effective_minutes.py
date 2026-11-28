"""Core effective-minute rules."""

from conftest import create_order, create_worker, dispatch, report


def test_effective_minutes_are_triple_intersection(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)

    response = dispatch(
        client,
        order,
        a,
        b,
        "2026-11-02T09:00:00Z",
        "2026-11-02T12:00:00Z",
    )
    assert response.status_code == 201

    # Primary reports before the order and leaves early; review reports late.
    report(client, 1, "2026-11-02T08:40:00Z", "2026-11-02T11:20:00Z")
    report(client, 2, "2026-11-02T09:45:00Z", "2026-11-02T12:30:00Z")

    source = client.get(f"/orders/{order}/workers/{a}/sources").json()
    assert source["total_minutes"] == 95  # 09:45 -> 11:20
    assert source["sources"][0]["start"] == "2026-11-02T09:45:00Z"
    assert source["sources"][0]["end"] == "2026-11-02T11:20:00Z"

    review_source = client.get(f"/orders/{order}/workers/{b}/sources").json()
    assert review_source["total_minutes"] == 95


def test_within_assignment_bounds(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z")
    report(client, 1, "2026-11-02T08:00:00Z", "2026-11-02T13:00:00Z")
    report(client, 2, "2026-11-02T08:00:00Z", "2026-11-02T13:00:00Z")

    assert client.get(f"/orders/{order}/workers/{a}/sources").json()["total_minutes"] == 60
    assert client.get(f"/orders/{order}/workers/{b}/sources").json()["total_minutes"] == 60

    timeline = client.get(f"/orders/{order}/timeline").json()
    assert timeline["effective_minutes"] == 60
    # The rest of the booked window has no double coverage.
    assert timeline["pending_explanation_minutes"] == 120



def test_pending_explanation_when_one_role_missing(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    # Review never reports.

    timeline = client.get(f"/orders/{order}/timeline").json()
    assert timeline["effective_minutes"] == 0
    assert timeline["pending_explanation_minutes"] == 180
    assert timeline["pending_explanation"][0]["missing_roles"] == ["review"]

    # No payable minutes: settlement must refuse, not pay from the plan.
    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    response = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "incomplete_coverage"


def test_pending_explanation_when_other_role_left_early(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T10:00:00Z")

    timeline = client.get(f"/orders/{order}/timeline").json()
    assert timeline["effective_minutes"] == 60
    assert timeline["pending_explanation_minutes"] == 120
    assert timeline["pending_explanation"][0]["missing_roles"] == ["review"]
    assert len(timeline["segments"]) == 2


def test_open_report_is_not_paid(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    client.post("/assignments/1/check-in", json={"check_in": "2026-11-02T09:00:00Z"})

    source = client.get(f"/orders/{order}/workers/{a}/sources").json()
    assert source["total_minutes"] == 0
    assert source["open_reports"][0]["reason"] == "attendance_open"


def test_same_worker_cannot_hold_both_roles(client):
    a = create_worker(client, "甲")
    b = create_worker(client, "乙")
    order = create_order(client)

    response = client.post(
        f"/orders/{order}/dispatch",
        json={
            "primary": {
                "role": "primary",
                "worker_id": a,
                "start": "2026-11-02T09:00:00Z",
                "end": "2026-11-02T12:00:00Z",
            },
            "review": {
                "role": "review",
                "worker_id": a,
                "start": "2026-11-02T09:00:00Z",
                "end": "2026-11-02T12:00:00Z",
            },
        },
    )
    assert response.status_code == 422  # rejected by the request model

    # Also rejected when introduced through a correction.
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    response = client.patch(
        "/assignments/2",
        json={"worker_id": a, "reason": "录入串行"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "same_worker_both_roles"
