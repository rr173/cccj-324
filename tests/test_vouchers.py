"""Service vouchers: batches, demand locking, redemption and refunds."""

import threading

from conftest import create_order, create_worker, dispatch, report

DAY = "2026-12-01"
DAY2 = "2026-12-02"
DAY3 = "2026-12-03"


def make_batch(client, customer="客户A", quantity=5, categories=("保洁",),
               start_date=DAY, end_date=DAY3):
    response = client.post(
        "/voucher-batches",
        json={
            "customer": customer,
            "quantity": quantity,
            "categories": list(categories),
            "start_date": start_date,
            "end_date": end_date,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def order_for(client, customer="客户A", day=DAY, **kwargs):
    return create_order(
        client,
        customer=customer,
        start=f"{day}T09:00:00Z",
        end=f"{day}T12:00:00Z",
        **kwargs,
    )


def lock(client, order_id, category="保洁", quantity=1):
    return client.post(
        f"/orders/{order_id}/voucher-lock",
        json={"category": category, "quantity": quantity},
    )


def voucher(client, order_id):
    return client.get(f"/orders/{order_id}/voucher").json()


def batches(client, customer="客户A"):
    return client.get("/voucher-batches", params={"customer": customer}).json()[
        "batches"
    ]


def serve(client, order_id, start=f"{DAY}T09:00:00Z", end=f"{DAY}T12:00:00Z"):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    dispatch(client, order_id, a, b, start, end)
    return a, b


def check_in(client, assignment_id, when=f"{DAY}T09:00:00Z"):
    return client.post(
        f"/assignments/{assignment_id}/check-in", json={"check_in": when}
    )


# ---------------------------------------------------------------------------
# batches


def test_batch_creation_and_query(client):
    batch = make_batch(client, quantity=7, categories=["保洁", "维修"])
    assert batch["quantity"] == 7
    assert batch["categories"] == ["保洁", "维修"]
    assert batch["start_date"] == DAY and batch["end_date"] == DAY3
    assert batch["remaining_quantity"] == 7
    assert batch["status"] == "active"
    assert len(batches(client)) == 1
    assert client.get(f"/voucher-batches/{batch['id']}").json()["quantity"] == 7


def test_batch_requires_positive_quantity_and_ordered_window(client):
    bad = client.post(
        "/voucher-batches",
        json={
            "customer": "客户A",
            "quantity": 0,
            "categories": ["保洁"],
            "start_date": DAY,
            "end_date": DAY3,
        },
    )
    assert bad.status_code == 422
    reversed_window = client.post(
        "/voucher-batches",
        json={
            "customer": "客户A",
            "quantity": 1,
            "categories": ["保洁"],
            "start_date": DAY3,
            "end_date": DAY3,
        },
    )
    assert reversed_window.status_code == 422


# ---------------------------------------------------------------------------
# locking


def test_lock_only_for_unreported_order_of_same_customer(client):
    make_batch(client)
    order = order_for(client)
    other_customer = order_for(client, customer="客户B")
    mismatch = lock(client, other_customer)
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["details"]["code"] == "voucher_insufficient"

    ok = lock(client, order, quantity=2)
    assert ok.status_code == 201, ok.text
    assert ok.json()["lock"]["status"] == "locked"
    assert ok.json()["lock"]["quantity"] == 2


def test_lock_blocked_after_reporting(client):
    make_batch(client)
    order = order_for(client)
    serve(client, order)
    assert check_in(client, 1).status_code == 201
    response = lock(client, order)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "voucher_order_already_reported"


def test_categories_and_dates_limit_locking(client):
    make_batch(client, categories=["保洁"], start_date=DAY, end_date=DAY2)
    wrong_category = lock(client, order_for(client), category="维修")
    assert wrong_category.status_code == 409
    assert wrong_category.json()["error"]["details"]["code"] == "voucher_insufficient"

    # The window is half-open [start, end): DAY2 is outside, DAY is inside.
    outside = lock(client, order_for(client, day=DAY2), category="保洁")
    assert outside.status_code == 409
    inside = lock(client, order_for(client, day=DAY), category="保洁")
    assert inside.status_code == 201, inside.text


def test_one_order_may_span_multiple_batches(client):
    first = make_batch(client, quantity=3)
    second = make_batch(client, quantity=4)
    order = order_for(client)
    response = lock(client, order, quantity=5)
    assert response.status_code == 201, response.text
    assert response.json()["lock"]["quantity"] == 5
    assert first["id"] != second["id"]


def test_earlier_lock_never_blocks_a_satisfiable_later_order(client):
    # Two batches of 3, each usable for either category.
    make_batch(client, quantity=3, categories=("保洁", "维修"))
    make_batch(client, quantity=3, categories=("保洁", "维修"))
    first = order_for(client)
    second = order_for(client)
    assert lock(client, first, quantity=3).status_code == 201
    # A batch may not be pinned to the first order: 3 + 3 still fits.
    assert lock(client, second, quantity=3).status_code == 201
    third = order_for(client)
    over = lock(client, third, quantity=1)
    assert over.status_code == 409
    assert over.json()["error"]["details"]["code"] == "voucher_insufficient"


def test_failed_lock_keeps_previous_locks_intact(client):
    make_batch(client, quantity=4)
    first = order_for(client)
    second = order_for(client)
    assert lock(client, first, quantity=2).status_code == 201
    failed = lock(client, second, quantity=3)
    assert failed.status_code == 409
    # The failed attempt consumed nothing: the first lock is still exactly 2
    # and one more unit is still available.
    assert voucher(client, first)["quantity"] == 2
    assert lock(client, second, quantity=1).status_code == 201
    # And a later order cannot exceed the remaining 0.
    third = order_for(client)
    assert lock(client, third, quantity=1).status_code == 201
    assert lock(client, order_for(client), quantity=1).status_code == 409
    assert voucher(client, third)["quantity"] == 1


def test_lock_retry_is_idempotent_and_conflicting_change_rejected(client):
    make_batch(client, quantity=4)
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    retry = lock(client, order, quantity=2)
    assert retry.status_code == 200, retry.text
    assert retry.json()["idempotent"] is True
    changed = lock(client, order, quantity=3)
    assert changed.status_code == 409
    assert changed.json()["error"]["details"]["code"] == "voucher_already_locked"


# ---------------------------------------------------------------------------
# cancellation


def test_lock_can_be_cancelled_before_reporting(client):
    make_batch(client, quantity=3)
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    cancelled = client.delete(f"/orders/{order}/voucher-lock")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["lock"]["status"] == "cancelled"
    assert voucher(client, order)["has_voucher"] is False

    # The order is back to normal service and can be locked again.
    serve(client, order)
    report(client, 1, f"{DAY}T09:00:00Z", f"{DAY}T12:00:00Z")
    report(client, 2, f"{DAY}T09:00:00Z", f"{DAY}T12:00:00Z")
    assert client.get(f"/orders/{order}/workers/1/sources").json()["total_minutes"] == 180


def test_cancel_after_reporting_is_rejected(client):
    make_batch(client)
    order = order_for(client)
    assert lock(client, order, quantity=1).status_code == 201
    serve(client, order)
    # First check-in already redeemed the quota; there is no lock left to
    # cancel and the reported evidence must not be unwound.
    assert check_in(client, 1).status_code == 201
    response = client.delete(f"/orders/{order}/voucher-lock")
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "voucher_lock_not_found"
    assert voucher(client, order)["status"] == "redeemed"


# ---------------------------------------------------------------------------
# deactivation


def test_disable_reclaims_remaining_but_only_when_locks_stay_covered(client):
    first = make_batch(client, quantity=2)
    make_batch(client, quantity=2)
    order = order_for(client)
    assert lock(client, order, quantity=3).status_code == 201

    blocked = client.post(f"/voucher-batches/{first['id']}/disable")
    assert blocked.status_code == 409
    assert (
        blocked.json()["error"]["details"]["code"]
        == "voucher_batch_disable_breaks_locks"
    )

    # Disabling the *other* batch would leave only 2 units for 3 locked -> 409.
    other = batches(client)[1]
    assert client.post(f"/voucher-batches/{other['id']}/disable").status_code == 409

    # With no locks, deactivation succeeds and the remaining quota is revoked.
    second_order = order_for(client)
    cancel = client.delete(f"/orders/{order}/voucher-lock")
    assert cancel.status_code == 200
    disabled = client.post(f"/voucher-batches/{first['id']}/disable")
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["status"] == "disabled"
    assert disabled.json()["remaining_quantity"] == 0
    assert disabled.json()["disabled_remaining_quantity"] == 2
    assert client.post(f"/voucher-batches/{first['id']}/disable").status_code == 409
    # The remaining active batch still covers the second order.
    assert lock(client, second_order, quantity=2).status_code == 201


# ---------------------------------------------------------------------------
# redemption


def test_first_check_in_redeems_whole_order_and_records_sources(client):
    first = make_batch(client, quantity=3)
    second = make_batch(client, quantity=4)
    order = order_for(client)
    assert lock(client, order, quantity=5).status_code == 201
    serve(client, order)

    first_report = client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    assert first_report.status_code == 201, first_report.text
    redemption = first_report.json()["voucher_redemption"]
    assert redemption["quantity"] == 5
    assert sum(line["quantity"] for line in redemption["lines"]) == 5
    assert {line["batch_id"] for line in redemption["lines"]} == {
        first["id"],
        second["id"],
    }

    # The second role's check-in must not deduct anything again.
    second_report = client.post(
        "/assignments/2/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    assert second_report.status_code == 201
    assert second_report.json()["voucher_redemption"]["id"] == redemption["id"]
    assert sum(b["redeemed_quantity"] for b in batches(client)) == 5
    assert sum(b["remaining_quantity"] for b in batches(client)) == 2


def test_redemption_sources_do_not_strand_other_locked_orders(client):
    # Batch 1 supports both categories (2 units), batch 2 supports only 保洁
    # (2 units).  Order 1 needs 保洁 x2, order 2 needs 维修 x2.  A naive greedy
    # redemption of order 1 could eat batch 1 and strand order 2.
    shared = make_batch(client, quantity=2, categories=("保洁", "维修"))
    special = make_batch(client, quantity=2, categories=("保洁",))
    first = order_for(client)
    second = order_for(client)
    assert lock(client, first, category="保洁", quantity=2).status_code == 201
    assert lock(client, second, category="维修", quantity=2).status_code == 201

    serve(client, first)
    response = client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    assert response.status_code == 201, response.text
    lines = response.json()["voucher_redemption"]["lines"]
    assert [(line["batch_id"], line["quantity"]) for line in lines] == [
        (special["id"], 2)
    ]
    assert shared["id"] not in {line["batch_id"] for line in lines}

    # The second order can still be redeemed from the shared batch.
    serve(client, second)
    second_report = client.post(
        "/assignments/3/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    assert second_report.status_code == 201, second_report.text


def test_second_check_in_of_other_role_and_retry_never_double_deduct(client):
    batch = make_batch(client, quantity=6)
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    serve(client, order)
    assert client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    ).status_code == 201
    assert client.post(
        "/assignments/2/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    ).status_code == 201
    retry = client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    assert retry.status_code == 409
    payload = client.get(f"/voucher-batches/{batch['id']}").json()
    assert payload["redeemed_quantity"] == 2
    assert payload["remaining_quantity"] == 4
    assert len(client.get("/voucher-redemptions").json()["redemptions"]) == 1


def test_order_without_voucher_still_serves_and_has_no_redemption(client):
    order = order_for(client)
    serve(client, order)
    assert client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    ).json()["voucher_redemption"] is None
    assert client.get(f"/orders/{order}/voucher").json()["status"] == "none"


# ---------------------------------------------------------------------------
# refunds


def test_refund_returns_whole_redemption_once(client):
    batch = make_batch(client, quantity=5)
    order = order_for(client)
    assert lock(client, order, quantity=3).status_code == 201
    serve(client, order)
    checked = client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    )
    redemption_id = checked.json()["voucher_redemption"]["id"]
    assert client.get(f"/voucher-batches/{batch['id']}").json()["remaining_quantity"] == 2

    refund = client.post(f"/voucher-redemptions/{redemption_id}/refund", json={})
    assert refund.status_code == 201, refund.text
    body = refund.json()
    assert body["refund"]["quantity"] == 3
    assert [(line["batch_id"], line["quantity"], line["restored"]) for line in body["refund"]["lines"]] == [
        (batch["id"], 3, True)
    ]
    assert body["redemption"]["status"] == "refunded"
    assert client.get(f"/voucher-batches/{batch['id']}").json()["remaining_quantity"] == 5

    again = client.post(f"/voucher-redemptions/{redemption_id}/refund", json={})
    assert again.status_code == 409
    assert again.json()["error"]["details"]["code"] == "voucher_already_refunded"


def test_refund_does_not_restore_a_disabled_batch(client):
    batch = make_batch(client, quantity=4)
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    serve(client, order)
    redemption_id = client.post(
        "/assignments/1/check-in", json={"check_in": f"{DAY}T09:00:00Z"}
    ).json()["voucher_redemption"]["id"]

    # 2 remain unredeemed; deactivation is allowed because no lock is pending.
    disabled = client.post(f"/voucher-batches/{batch['id']}/disable")
    assert disabled.status_code == 200, disabled.text
    refund = client.post(f"/voucher-redemptions/{redemption_id}/refund", json={})
    assert refund.status_code == 201, refund.text
    assert refund.json()["refund"]["lines"][0]["restored"] is False
    payload = client.get(f"/voucher-batches/{batch['id']}").json()
    assert payload["remaining_quantity"] == 0
    # The returned units are not spendable: a new order cannot lock them.
    assert lock(client, order_for(client), quantity=1).status_code == 409


def test_refund_does_not_rewrite_attendance_or_pay_evidence(client):
    make_batch(client, quantity=4)
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    dispatch(client, order, a, b, f"{DAY}T09:00:00Z", f"{DAY}T12:00:00Z")
    report(client, 1, f"{DAY}T09:00:00Z", f"{DAY}T12:00:00Z")
    report(client, 2, f"{DAY}T09:00:00Z", f"{DAY}T12:00:00Z")
    before_sources = client.get(f"/orders/{order}/workers/{a}/sources").json()
    before_attendance = client.get("/assignments/1/attendance").json()
    evidence = client.get("/assignments/1/history").json()

    redemption_id = client.get(f"/orders/{order}/voucher").json()["redemption"]["id"]
    assert client.post(f"/voucher-redemptions/{redemption_id}/refund", json={}).status_code == 201

    assert client.get(f"/orders/{order}/workers/{a}/sources").json() == before_sources
    assert client.get("/assignments/1/attendance").json() == before_attendance
    assert client.get("/assignments/1/history").json() == evidence


# ---------------------------------------------------------------------------
# concurrency


def test_concurrent_locks_never_oversell(client):
    make_batch(client, quantity=5)
    orders = [order_for(client) for _ in range(4)]
    barrier = threading.Barrier(4)
    responses = []
    lock_guard = threading.Lock()

    def attempt(order_id):
        barrier.wait()
        response = lock(client, order_id, quantity=2)
        with lock_guard:
            responses.append(response)

    threads = [threading.Thread(target=attempt, args=(order,)) for order in orders]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    created = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 409]
    # 2 x 2 = 4 fits in 5, the third would need 6.
    assert len(created) == 2
    assert len(rejected) == 2
    locked = sum(
        item["lock"]["quantity"]
        for order in orders
        for item in [voucher(client, order)]
        if item["lock"] is not None
    )
    assert locked == 4


def test_concurrent_locks_and_cancel_keep_consistency(client):
    make_batch(client, quantity=2)
    first = order_for(client)
    second = order_for(client)
    assert lock(client, first, quantity=2).status_code == 201

    barrier = threading.Barrier(2)
    results = {}

    def attempt():
        barrier.wait()
        results["lock"] = lock(client, second, quantity=2)

    def cancel():
        barrier.wait()
        results["cancel"] = client.delete(f"/orders/{first}/voucher-lock")

    threads = [threading.Thread(target=attempt), threading.Thread(target=cancel)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Both orders can never hold 2 units of a 2-unit batch at the same time:
    # if the lock committed first, it must have failed, and if it succeeded the
    # cancellation must have committed first.
    lock_ok = results["lock"].status_code == 201
    cancel_ok = results["cancel"].status_code == 200
    assert cancel_ok is True
    first_lock = voucher(client, first)["lock"]
    second_lock = voucher(client, second)["lock"]
    if lock_ok:
        # The lock was serialised after the cancellation.
        assert first_lock is None
        assert second_lock["quantity"] == 2
    else:
        assert results["lock"].json()["error"]["details"]["code"] == "voucher_insufficient"
        # The lock was serialised before the cancellation: it failed cleanly
        # without touching the first order's quota, and the cancellation that
        # followed released the first order, so nothing is held now.
        assert second_lock is None
        assert first_lock is None
        assert client.get(f"/voucher-batches/1").json()["remaining_quantity"] == 2


# ---------------------------------------------------------------------------
# redemption/refund boundaries and aliases


def test_redemption_is_not_reversed_by_a_later_refund_of_another_order(client):
    # Two batches: B1 covers 保洁 only, B2 covers both.  Both orders lock 1.
    special = make_batch(client, quantity=1, categories=("保洁",))
    shared = make_batch(client, quantity=1, categories=("保洁", "维修"))
    first = order_for(client)
    second = order_for(client)
    assert lock(client, first, category="保洁", quantity=1).status_code == 201
    assert lock(client, second, category="维修", quantity=1).status_code == 201
    serve(client, first)
    serve(client, second)
    first_id = check_in(client, 1).json()["voucher_redemption"]["id"]
    # The 保洁 order must take the 保洁-only batch to keep 维修 satisfiable.
    first_lines = client.get(f"/voucher-redemptions/{first_id}").json()["lines"]
    assert [line["batch_id"] for line in first_lines] == [special["id"]]
    second_id = check_in(client, 3).json()["voucher_redemption"]["id"]
    second_lines = client.get(f"/voucher-redemptions/{second_id}").json()["lines"]
    assert [line["batch_id"] for line in second_lines] == [shared["id"]]

    assert client.post(f"/voucher-redemptions/{first_id}/refund", json={}).status_code == 201
    # The historical second-order provenance is untouched.
    after = client.get(f"/voucher-redemptions/{second_id}").json()
    assert [line["batch_id"] for line in after["lines"]] == [shared["id"]]
    assert client.get(f"/voucher-redemptions/{second_id}").json()["status"] == "redeemed"


def test_refund_aliases_by_order_and_result_query(client):
    make_batch(client, quantity=2)
    order = order_for(client)
    assert lock(client, order, quantity=2).status_code == 201
    serve(client, order)
    assert check_in(client, 1).status_code == 201
    refunded = client.post(f"/orders/{order}/voucher-refund", json={})
    assert refunded.status_code == 201, refunded.text
    refund_id = refunded.json()["refund"]["id"]
    assert client.get(f"/voucher-refunds/{refund_id}").json()["quantity"] == 2
    assert client.get(f"/orders/{order}/voucher-refund").json()["id"] == refund_id
    # A second refund through the order-scoped route is refused too.
    assert client.post(f"/orders/{order}/voucher-refund", json={}).status_code == 409


def test_lock_aliases_and_batch_deactivate_alias(client):
    batch = make_batch(client, quantity=2)
    order = order_for(client)
    created = client.post(
        f"/orders/{order}/voucher-locks", json={"category": "保洁", "quantity": 2}
    )
    assert created.status_code == 201, created.text
    cancelled = client.post(f"/orders/{order}/voucher-locks/cancel")
    assert cancelled.status_code == 200
    assert voucher(client, order)["has_voucher"] is False
    assert client.post(f"/voucher-batches/{batch['id']}/deactivate").status_code == 200


def test_unknown_batch_and_missing_redemption_are_404(client):
    batch = make_batch(client, quantity=2)
    order = order_for(client)
    assert client.post("/voucher-batches/999/disable").status_code == 404
    assert client.get(f"/voucher-batches/{batch['id']}").status_code == 200
    assert client.get(f"/orders/{order}/voucher-redemption").status_code == 404


def test_batch_accepts_alias_field_names_and_timestamp_dates(client):
    response = client.post(
        "/voucher-batches",
        json={
            "customer": "客户A",
            "count": 3,
            "service_categories": "保洁",
            "valid_from": f"{DAY}T00:00:00Z",
            "valid_to": f"{DAY3}T00:00:00Z",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["quantity"] == 3
    assert body["categories"] == ["保洁"]
    assert body["start_date"] == DAY
    assert body["end_date"] == DAY3
    order = order_for(client)
    locked = client.post(
        f"/orders/{order}/voucher-lock",
        json={"service_category": "保洁", "count": 2},
    )
    assert locked.status_code == 201, locked.text
    assert locked.json()["lock"]["quantity"] == 2


def test_partial_refund_request_is_rejected_without_changing_state(client):
    make_batch(client, quantity=4)
    order = order_for(client)
    assert lock(client, order, quantity=3).status_code == 201
    serve(client, order)
    redemption = check_in(client, 1).json()["voucher_redemption"]
    partial = client.post(
        f"/voucher-redemptions/{redemption['id']}/refund",
        json={"quantity": 1},
    )
    assert partial.status_code == 409
    assert partial.json()["error"]["details"]["code"] == "voucher_refund_must_be_full"
    assert client.get(f"/voucher-redemptions/{redemption['id']}").json()["status"] == "redeemed"
    correct = client.post(f"/voucher-redemptions/{redemption['id']}/refund", json={})
    assert correct.status_code == 201
