"""Price freezing and order-level rules."""

from conftest import create_order, create_worker, dispatch, report


def test_prices_are_frozen_when_order_is_created(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client, primary=60, review=20)
    before = client.get(f"/orders/{order}").json()
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    after = client.get(f"/orders/{order}").json()

    assert before["primary_price_cents_per_minute"] == 60
    assert before["prices_frozen_at"] == after["prices_frozen_at"]
    assert after["primary_price_cents_per_minute"] == 60
    assert after["review_price_cents_per_minute"] == 20


def test_prices_are_snapshotted_into_each_source(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client, primary=60, review=20)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")

    primary = client.get(f"/orders/{order}/workers/{a}/sources").json()
    review = client.get(f"/orders/{order}/workers/{b}/sources").json()
    assert primary["sources"][0]["price_cents_per_minute"] == 60
    assert review["sources"][0]["price_cents_per_minute"] == 20
    assert primary["total_amount_cents"] == 180 * 60
    assert review["total_amount_cents"] == 180 * 20


def test_order_rejects_non_positive_duration(client):
    response = client.post(
        "/orders",
        json={
            "customer": "A",
            "start": "2026-11-02T09:00:00Z",
            "end": "2026-11-02T09:00:00Z",
            "primary_price_cents_per_minute": 60,
            "review_price_cents_per_minute": 20,
        },
    )
    assert response.status_code == 422


def test_timestamps_must_be_whole_minutes(client):
    response = client.post(
        "/orders",
        json={
            "customer": "A",
            "start": "2026-11-02T09:00:30Z",
            "end": "2026-11-02T12:00:00Z",
            "primary_price_cents_per_minute": 60,
            "review_price_cents_per_minute": 20,
        },
    )
    assert response.status_code == 422


def test_timezone_offsets_normalise(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(
        client, start="2026-11-02T17:00:00+08:00", end="2026-11-02T20:00:00+08:00"
    )
    payload = client.get(f"/orders/{order}").json()
    assert payload["start"] == "2026-11-02T09:00:00Z"
    assert payload["end"] == "2026-11-02T12:00:00Z"


def test_same_role_double_dispatch_is_rejected(client):
    a, b, c, d = (
        create_worker(client, name) for name in ("甲", "乙", "丙", "丁")
    )
    order = create_order(client, start="2026-11-02T09:00:00Z", end="2026-11-02T13:00:00Z")
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")

    # A second review shift overlapping the first is ambiguous, so rejected.
    response = dispatch(
        client, order, c, d, "2026-11-02T11:00:00Z", "2026-11-02T12:30:00Z"
    )
    assert response.status_code == 409
    details = response.json()["error"]["details"]
    assert details["code"] == "role_schedule_overlap"
    assert details["role"] == "primary"

    # A hand-over at a clean boundary is allowed.
    handover = dispatch(
        client, order, c, d, "2026-11-02T12:00:00Z", "2026-11-02T13:00:00Z"
    )
    assert handover.status_code == 201, handover.text
    assignments = client.get(f"/orders/{order}/assignments").json()["assignments"]
    assert len(assignments) == 4


def test_worker_cannot_take_two_roles_on_one_order(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")

    response = client.patch("/assignments/1", json={"worker_id": b, "reason": "换人"})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "same_worker_both_roles"


def test_worker_change_retires_old_report(client):
    a, b, c = create_worker(client, "甲"), create_worker(client, "乙"), create_worker(client, "丙")
    order = create_order(client)
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")

    replaced = client.patch(
        "/assignments/1", json={"worker_id": c, "reason": "换人"}
    )
    assert replaced.status_code == 200, replaced.text

    # Old worker is no longer paid; the new worker has to report.
    assert client.get(f"/orders/{order}/workers/{a}/sources").json()["total_minutes"] == 0
    history = client.get("/assignments/1/attendance").json()["history"]
    assert all(row["is_current"] is False for row in history)

    report(client, 2, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    assert client.get(f"/orders/{order}/workers/{c}/sources").json()["total_minutes"] == 180
