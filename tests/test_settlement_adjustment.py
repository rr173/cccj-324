"""Settlement immutability, corrections and remainder-only adjustments."""

from conftest import create_order, create_worker, dispatch, report


def setup(client):
    """Order 09:00-12:00. 甲 (primary) reports the whole window, 乙 (review)
    reports from 09:30, so 甲 is initially paid 150 minutes."""
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(
        client,
        start="2026-11-02T09:00:00Z",
        end="2026-11-02T12:00:00Z",
        primary=60,
        review=20,
    )
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:30:00Z", "2026-11-02T12:00:00Z")
    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    return a, b, order, period


def correct_review_check_in(client, b, when, reason="复核报到时间录错"):
    return client.patch(
        "/assignments/2/attendance",
        json={"worker_id": b, "check_in": when, "reason": reason},
    )


def test_settlement_freezes_evidence_version_and_sources(client):
    a, b, order, period = setup(client)
    payload = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    assert payload["total_minutes"] == 150
    assert payload["total_amount_cents"] == 150 * 60
    assert payload["evidence"]["version"] == 5
    assert payload["evidence"]["snapshot"]["evidence_version"] == 5
    assert payload["sources"][0]["assignment_version_id"] == 1
    assert payload["sources"][0]["attendance_version_id"] == 2
    assert payload["status"] == "settled"


def test_correction_after_settlement_does_not_change_amount(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    correction = correct_review_check_in(
        client, b, "2026-11-02T09:00:00Z", "复核实际09:00到岗"
    )
    assert correction.status_code == 200

    unchanged = client.get(f"/settlements/{settlement['id']}").json()
    assert unchanged["total_minutes"] == 150
    assert unchanged["total_amount_cents"] == 9000
    assert unchanged["evidence"]["version"] == 5  # still the frozen evidence

    adjustment = client.post(
        f"/settlements/{settlement['id']}/adjust",
        json={"reason": "复核报到更正，补足甲多出的时段"},
    )
    assert adjustment.status_code == 201, adjustment.text
    body = adjustment.json()["adjustment"]
    assert body["delta_minutes"] == 30
    assert body["delta_amount_cents"] == 1800
    assert body["evidence"]["version"] == 6
    # The snapshot pins the partner evidence version that caused the delta.
    review_report = [
        row
        for row in body["evidence"]["snapshot"]["attendance_versions"]
        if row["assignment_id"] == 2
    ][0]
    assert review_report["id"] == 5
    # The worker's own source rows are unchanged...
    assert body["sources"][0]["attendance_version_id"] == 2
    # ...but the *new* paid window is recorded on the adjustment line/source.
    assert body["lines"][0]["new_minutes"] == 180

    final = client.get(f"/settlements/{settlement['id']}").json()
    assert final["total_amount_cents"] == 9000  # original row untouched
    assert final["adjustment_total_cents"] == 1800
    assert final["adjustments"][0]["reason"]


def test_second_correction_delta_is_only_the_remainder(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    correct_review_check_in(client, b, "2026-11-02T09:15:00Z")
    first = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "第一次差额"}
    ).json()["adjustment"]
    assert first["delta_minutes"] == 15
    assert first["delta_amount_cents"] == 900

    correct_review_check_in(client, b, "2026-11-02T09:00:00Z")
    second = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "第二次差额"}
    ).json()["adjustment"]
    # New evidence supports +30 vs the original settlement, +15 already paid.
    assert second["delta_minutes"] == 15
    assert second["delta_amount_cents"] == 900

    final = client.get(f"/settlements/{settlement['id']}").json()
    assert final["total_minutes"] == 150
    assert final["adjustment_total_cents"] == 1800
    assert final["total_amount_cents"] + final["adjustment_total_cents"] == 10800

    again = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "重复"}
    )
    assert again.status_code == 409
    assert again.json()["error"]["details"]["code"] == "no_outstanding_difference"


def test_negative_adjustment_when_minutes_reduced(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    correct_review_check_in(client, b, "2026-11-02T10:00:00Z", "复核实际10:00才到")
    body = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "扣减"}
    ).json()["adjustment"]
    assert body["delta_minutes"] == -30
    assert body["delta_amount_cents"] == -1800

    final = client.get(f"/settlements/{settlement['id']}").json()
    assert final["total_amount_cents"] == 9000
    assert final["adjustment_total_cents"] == -1800


def test_correction_affects_both_partners_but_only_adjusted_once(client):
    """A correction changes both partners' payable minutes.  Each partner's
    own settlement is adjusted; neither amount is rewritten."""
    a, b, order, period = setup(client)
    sa = client.post("/settlements", json={"worker_id": a, "period_id": period}).json()
    sb = client.post("/settlements", json={"worker_id": b, "period_id": period}).json()
    assert sa["total_minutes"] == 150
    assert sb["total_minutes"] == 150

    correct_review_check_in(client, b, "2026-11-02T09:00:00Z")
    adj_a = client.post(
        f"/settlements/{sa['id']}/adjust", json={"reason": "复核到岗更正"}
    ).json()["adjustment"]
    adj_b = client.post(
        f"/settlements/{sb['id']}/adjust", json={"reason": "本人到岗更正"}
    ).json()["adjustment"]
    assert adj_a["delta_minutes"] == 30
    assert adj_b["delta_minutes"] == 30

    # Both originals keep their frozen totals.
    assert client.get(f"/settlements/{sa['id']}").json()["total_amount_cents"] == 9000
    assert client.get(f"/settlements/{sb['id']}").json()["total_amount_cents"] == 3000


def test_resettling_same_period_is_blocked(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    response = client.post("/settlements", json={"worker_id": a, "period_id": period})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["settlement_id"] == settlement["id"]


def test_settlement_evidence_is_queryable(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    snapshot = settlement["evidence"]["snapshot"]
    assert snapshot["kind"] == "settlement"
    assert snapshot["attendance_versions"][0]["id"] == 2
    assert snapshot["orders"][0]["primary_price_cents"] == 60
    assert snapshot["computed"]["total_minutes"] == 150

    sources = client.get(f"/workers/{a}/sources", params={"period_id": period}).json()
    assert sources["sources"][0]["attendance_version_id"] == 2


def test_adjustment_blocked_by_new_conflict(client):
    """If evidence changed into a double-pay conflict, adjust must refuse."""
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    other = create_order(
        client,
        customer="客户2",
        start="2026-11-02T10:00:00Z",
        end="2026-11-02T11:00:00Z",
        primary=70,
        review=20,
    )
    c = create_worker(client, "丙")
    dispatch(
        client, other, a, c, "2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z"
    )
    report(client, 3, "2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z")
    report(client, 4, "2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z")

    response = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "冲突中"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "worker_time_overlap"


def test_entire_line_can_drop_out(client):
    """If a correction removes all payable minutes for an order, the
    adjustment reverses the full original line, not a partial amount."""
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    # Review actually arrived only after the order ended: no double coverage.
    response = client.patch(
        "/assignments/2/attendance",
        json={
            "worker_id": b,
            "check_in": "2026-11-02T12:00:00Z",
            "check_out": "2026-11-02T12:30:00Z",
            "reason": "复核未在订单时段内到岗",
        },
    )
    assert response.status_code == 200, response.text
    body = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "整单撤销"}
    ).json()["adjustment"]
    assert body["delta_minutes"] == -150
    assert body["delta_amount_cents"] == -9000
    assert body["lines"][0]["new_minutes"] == 0

    final = client.get(f"/settlements/{settlement['id']}").json()
    assert final["total_amount_cents"] == 9000
    assert final["adjustment_total_cents"] == -9000


def test_adjustment_records_pending_explanation_acknowledgement(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    correct_review_check_in(client, b, "2026-11-02T10:00:00Z")
    body = client.post(
        f"/settlements/{settlement['id']}/adjust",
        json={"reason": "扣减并确认未覆盖时段", "acknowledge_pending_explanation": True},
    ).json()["adjustment"]
    computed = body["evidence"]["snapshot"]["computed"]
    assert computed["pending_explanation_acknowledged"] is True
    assert computed["pending_explanation"]


def test_assignment_moved_out_of_period_reverses_settlement(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    assert settlement["total_minutes"] == 150

    # Move the whole order to the next day: this line no longer belongs to
    # the settled period, so the adjustment must reverse it entirely.
    client.patch(
        "/assignments/1",
        json={
            "worker_id": a,
            "start": "2026-11-03T09:00:00Z",
            "end": "2026-11-03T12:00:00Z",
            "reason": "整单改期",
        },
    )
    client.patch(
        "/assignments/2",
        json={
            "worker_id": b,
            "start": "2026-11-03T09:00:00Z",
            "end": "2026-11-03T12:00:00Z",
            "reason": "整单改期",
        },
    )
    body = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "整单改期冲回"}
    ).json()["adjustment"]
    assert body["delta_minutes"] == -150
    assert body["delta_amount_cents"] == -9000
    # Evidence for the now-outside order is still pinned in the snapshot.
    assert body["evidence"]["snapshot"]["orders"][0]["id"] == order


def test_correction_can_bring_new_order_into_period(client):
    a, b, order, period = setup(client)
    settlement = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()

    # A second order for the same worker, same period, with full coverage.
    second = create_order(
        client,
        customer="客户B",
        start="2026-11-02T14:00:00Z",
        end="2026-11-02T15:00:00Z",
        primary=50,
        review=10,
    )
    c = create_worker(client, "丙")
    dispatch(
        client, second, a, c, "2026-11-02T14:00:00Z", "2026-11-02T15:00:00Z"
    )
    report(client, 3, "2026-11-02T14:00:00Z", "2026-11-02T15:00:00Z")
    report(client, 4, "2026-11-02T14:00:00Z", "2026-11-02T15:00:00Z")

    body = client.post(
        f"/settlements/{settlement['id']}/adjust", json={"reason": "补记新订单"}
    ).json()["adjustment"]
    assert body["delta_minutes"] == 60
    assert body["delta_amount_cents"] == 60 * 50


def test_conflict_wholly_outside_period_does_not_block(client):
    a, b, order, period = setup(client)
    # The conflict is created on a *different* day, outside the settled period.
    other = create_order(
        client,
        customer="客户C",
        start="2026-11-10T09:00:00Z",
        end="2026-11-10T10:00:00Z",
    )
    c = create_worker(client, "丁")
    dispatch(
        client, other, a, c, "2026-11-10T09:00:00Z", "2026-11-10T10:00:00Z"
    )
    report(client, 3, "2026-11-10T09:00:00Z", "2026-11-10T10:00:00Z")
    report(client, 4, "2026-11-10T09:00:00Z", "2026-11-10T10:00:00Z")
    # Overlap the two orders for a second pair of workers is irrelevant; the
    # 11-02 period has no conflict.
    response = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    )
    assert response.status_code == 201
