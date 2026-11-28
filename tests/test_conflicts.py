"""Cross-order double-pay prevention and conflict blocking."""

import pytest

from conftest import create_order, create_worker, dispatch, report


def setup_two_orders(client):
    a, b, c, d = (create_worker(client, name) for name in "甲乙丙丁")
    order1 = create_order(
        client,
        customer="客户1",
        start="2026-11-02T09:00:00Z",
        end="2026-11-02T12:00:00Z",
        primary=60,
        review=20,
    )
    order2 = create_order(
        client,
        customer="客户2",
        start="2026-11-02T11:00:00Z",
        end="2026-11-02T14:00:00Z",
        primary=80,
        review=30,
    )
    dispatch(
        client, order1, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z"
    )
    dispatch(
        client, order2, a, c, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z"
    )
    return dict(a=a, b=b, c=c, d=d, order1=order1, order2=order2)


def test_overlapping_actual_minutes_block_settlement(client):
    ids = setup_two_orders(client)

    # Worker a really is at order1 until 12:00 and at order2 from 11:00.
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 3, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")
    report(client, 4, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")

    conflicts = client.get(f"/workers/{ids['a']}/conflicts").json()
    assert conflicts["has_conflict"] is True
    overlap = conflicts["conflicts"][0]
    assert overlap["start"] == "2026-11-02T11:00:00Z"
    assert overlap["end"] == "2026-11-02T12:00:00Z"
    assert {s["order_id"] for s in overlap["sources"]} == {ids["order1"], ids["order2"]}

    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    response = client.post(
        "/settlements", json={"worker_id": ids["a"], "period_id": period}
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["details"]["code"] == "worker_time_overlap"
    assert error["details"]["conflicts"][0]["minutes"] == 60

    # The partner at order2 is unaffected and settles normally.
    ok = client.post(
        "/settlements", json={"worker_id": ids["c"], "period_id": period}
    )
    assert ok.status_code == 201
    assert ok.json()["total_minutes"] == 180  # 11:00-14:00, primary partner present


def test_conflict_detection_is_order_independent(client):
    """Recording order must not decide which order gets paid."""
    ids = setup_two_orders(client)
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 3, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")
    report(client, 4, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")

    first = client.get(f"/workers/{ids['a']}/conflicts").json()
    # A third order recorded later, overlapping neither, changes nothing.
    order3 = create_order(
        client,
        customer="客户3",
        start="2026-11-03T09:00:00Z",
        end="2026-11-03T10:00:00Z",
    )
    dispatch(
        client, order3, ids["a"], ids["d"], "2026-11-03T09:00:00Z", "2026-11-03T10:00:00Z"
    )
    second = client.get(f"/workers/{ids['a']}/conflicts").json()
    assert first["conflicts"] == second["conflicts"]


def test_no_overlap_no_conflict(client):
    ids = setup_two_orders(client)
    # Primary leaves order1 at 11:00, so paid minutes never collide.
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 3, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")
    report(client, 4, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")

    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    response = client.post(
        "/settlements", json={"worker_id": ids["a"], "period_id": period}
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["total_minutes"] == 120 + 180
    assert [line["order_id"] for line in payload["lines"]] == [
        ids["order1"],
        ids["order2"],
    ]


def test_settlement_is_cross_order(client):
    ids = setup_two_orders(client)
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 3, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")
    report(client, 4, "2026-11-02T11:00:00Z", "2026-11-02T14:00:00Z")

    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    payload = client.post(
        "/settlements", json={"worker_id": ids["a"], "period_id": period}
    ).json()
    assert len(payload["sources"]) == 2
    assert payload["total_amount_cents"] == 120 * 60 + 180 * 80


def test_periods_cannot_overlap(client):
    client.post(
        "/periods",
        json={"label": "A", "start_date": "2026-11-01", "end_date": "2026-11-16"},
    )
    response = client.post(
        "/periods",
        json={"label": "B", "start_date": "2026-11-15", "end_date": "2026-11-30"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "period_overlap"

    # Back-to-back half-open periods are fine.
    ok = client.post(
        "/periods",
        json={"label": "B", "start_date": "2026-11-16", "end_date": "2026-11-30"},
    )
    assert ok.status_code == 201


def test_period_clips_pay(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(
        client,
        start="2026-11-15T22:00:00Z",
        end="2026-11-16T02:00:00Z",
        primary=60,
        review=20,
    )
    dispatch(
        client, order, a, b, "2026-11-15T22:00:00Z", "2026-11-16T02:00:00Z"
    )
    report(client, 1, "2026-11-15T22:00:00Z", "2026-11-16T02:00:00Z")
    report(client, 2, "2026-11-15T22:00:00Z", "2026-11-16T02:00:00Z")

    period1 = client.post(
        "/periods",
        json={"label": "上", "start_date": "2026-11-15", "end_date": "2026-11-16"},
    ).json()["id"]
    payload = client.post(
        "/settlements", json={"worker_id": a, "period_id": period1}
    ).json()
    assert payload["total_minutes"] == 120  # 22:00-24:00 only
