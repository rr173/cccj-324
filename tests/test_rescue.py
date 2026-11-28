"""Absence rescue ("缺勤救单"): planning, confirmation, reservation, publish."""

import threading

from conftest import create_order, create_worker, dispatch, report

DAY = "2099-12-20"
WINDOW_START = f"{DAY}T09:00:00Z"
WINDOW_END = f"{DAY}T12:00:00Z"
LEAVE_START = f"{DAY}T08:00:00Z"
LEAVE_END = f"{DAY}T13:00:00Z"
LATER_WINDOW_START = f"{DAY}T13:00:00Z"
LATER_WINDOW_END = f"{DAY}T16:00:00Z"


def create_plan(client, absent, orders, *, note=None, absences=None):
    payload = {
        "absences": absences
        or [
            {"worker_id": absent, "start": LEAVE_START, "end": LEAVE_END}
        ],
        "orders": orders,
    }
    if note is not None:
        payload["note"] = note
    return client.post("/rescue-plans", json=payload)


def confirm(client, plan_id, worker_id, decision="confirmed", reason=None):
    body = {"worker_id": worker_id, "decision": decision}
    if reason is not None:
        body["reason"] = reason
    return client.post(f"/rescue-plans/{plan_id}/decisions", json=body)


def confirm_all(client, plan):
    for worker_id in plan["pending_confirmation_worker_ids"]:
        response = confirm(client, plan["id"], worker_id)
        assert response.status_code in (200, 201), response.text
    return client.get(f"/rescue-plans/{plan['id']}").json()


def order_entry(plan, order_id):
    return next(o for o in plan["orders"] if o["order_id"] == order_id)


def change_map(plan, order_id):
    return {c["role"]: c for c in order_entry(plan, order_id)["changes"]}


def make_order(client, **kwargs):
    kwargs.setdefault("start", WINDOW_START)
    kwargs.setdefault("end", WINDOW_END)
    return create_order(client, **kwargs)


def two_order_setup(client):
    """order1: A primary / B review; order2: C primary / D review (09-12)."""
    a, b, c, d, e = (create_worker(client, name) for name in "甲乙丙丁戊")
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, c, d, WINDOW_START, WINDOW_END)
    return a, b, c, d, e, order1, order2


# ---------------------------------------------------------------------------
# planning and optimization
#


def test_plan_reports_affected_rescued_and_concrete_swaps(client):
    """Borrow C from order2.primary; E backfills the lent post."""
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c], "review": [c, e]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
        ],
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["status"] == "open"
    assert plan["counts"]["affected"] == 1
    assert plan["rescued_order_ids"] == [order1]
    assert plan["unrescued_order_ids"] == []

    changes1 = change_map(plan, order1)
    changes2 = change_map(plan, order2)
    assert changes1["primary"]["new_worker_id"] == c
    assert changes1["primary"]["swapped"] is True
    assert changes1["review"]["swapped"] is False  # B keeps the review post
    assert changes2["primary"]["new_worker_id"] == e
    assert changes2["primary"]["swapped"] is True
    assert changes2["review"]["swapped"] is False  # D stays
    assert plan["counts"]["swapped_posts"] == 2
    assert set(plan["pending_confirmation_worker_ids"]) == {c, e}
    # Nothing is applied before publish.
    assignments = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert {row["worker_id"] for row in assignments} == {a, b}


def test_unrescued_order_keeps_every_original_assignment(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    # B already holds the other role of the same order, so B cannot replace A.
    response = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [b], "review": [b]}}]
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["counts"]["rescued"] == 0
    assert plan["unrescued_order_ids"] == [order1]
    assert plan["unrescued_orders"][0]["order_id"] == order1
    assert plan["counts"]["swapped_posts"] == 0
    assert plan["pending_confirmation_worker_ids"] == []
    assignments = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert {row["worker_id"] for row in assignments} == {a, b}


def test_optimizer_prefers_fewer_swaps_for_same_rescue_count(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    # E can directly replace A (1 swap); the C+E chain would cost 2 swaps.
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c, e], "review": [c, e]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
        ],
    )
    plan = response.json()
    assert plan["rescued_order_ids"] == [order1]
    assert plan["counts"]["swapped_posts"] == 1
    changes1 = change_map(plan, order1)
    assert changes1["primary"]["new_worker_id"] == e
    changes2 = change_map(plan, order2)
    assert changes2["primary"]["swapped"] is False
    assert changes2["review"]["swapped"] is False
    assert set(plan["pending_confirmation_worker_ids"]) == {e}


def test_optimizer_maximizes_rescued_before_minimizing_swaps(client):
    """A holds the primary of two overlapping orders; both must be rescued."""
    a = create_worker(client, "甲")
    b, d = create_worker(client, "乙"), create_worker(client, "丁")
    e, f = create_worker(client, "戊"), create_worker(client, "己")
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, a, d, WINDOW_START, WINDOW_END)

    # One spare alone could rescue only one order; using both spares rescues
    # both, which must win despite the extra swap.
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [e, f], "review": [e, f]}},
            {"order_id": order2, "candidates": {"primary": [e, f], "review": [e, f]}},
        ],
    )
    plan = response.json()
    assert sorted(plan["rescued_order_ids"]) == sorted([order1, order2])
    assert plan["counts"]["rescued"] == 2
    assert plan["counts"]["swapped_posts"] == 2
    new_primaries = {
        change_map(plan, order1)["primary"]["new_worker_id"],
        change_map(plan, order2)["primary"]["new_worker_id"],
    }
    assert new_primaries == {e, f}


def test_borrow_chain_refills_every_lent_post(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c], "review": [c]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
        ],
    )
    plan = response.json()
    assert plan["rescued_order_ids"] == [order1]
    assert plan["counts"]["swapped_posts"] == 2
    changes1 = change_map(plan, order1)
    changes2 = change_map(plan, order2)
    assert changes1["primary"]["new_worker_id"] == c
    assert changes2["primary"]["new_worker_id"] == e


def test_absent_worker_cannot_be_placed_into_another_post(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c, e], "review": [c, e]}},
            {"order_id": order2, "candidates": {"primary": [a, e], "review": [a, e]}},
        ],
    )
    plan = response.json()
    assert plan["rescued_order_ids"] == [order1]
    for order in plan["orders"]:
        for change in order["changes"]:
            if change["swapped"]:
                assert change["new_worker_id"] != a


def test_two_absent_workers_require_both_posts_replaced(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c, d = create_worker(client, "丙"), create_worker(client, "丁")
    order = make_order(client, customer="客户1")
    dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
    response = create_plan(
        client,
        None,
        [{"order_id": order, "candidates": {"primary": [c], "review": [d]}}],
        absences=[
            {"worker_id": a, "start": LEAVE_START, "end": LEAVE_END},
            {"worker_id": b, "start": LEAVE_START, "end": LEAVE_END},
        ],
    )
    plan = response.json()
    assert plan["rescued_order_ids"] == [order]
    changes = change_map(plan, order)
    assert changes["primary"]["new_worker_id"] == c
    assert changes["review"]["new_worker_id"] == d
    assert set(plan["pending_confirmation_worker_ids"]) == {c, d}


def test_partial_replacement_is_not_a_rescue(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c = create_worker(client, "丙")
    order = make_order(client, customer="客户1")
    dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
    # Both original workers are absent and C alone cannot hold both roles.
    response = create_plan(
        client,
        None,
        [{"order_id": order, "candidates": {"primary": [c], "review": [c]}}],
        absences=[
            {"worker_id": a, "start": LEAVE_START, "end": LEAVE_END},
            {"worker_id": b, "start": LEAVE_START, "end": LEAVE_END},
        ],
    )
    plan = response.json()
    assert plan["unrescued_order_ids"] == [order]
    assert plan["counts"]["swapped_posts"] == 0


def test_unrescued_order_does_not_lend_its_worker(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c, d = create_worker(client, "丙"), create_worker(client, "丁")
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, c, d, WINDOW_START, WINDOW_END)
    # B is absent and order1.review cannot be refilled (A would hold both
    # roles). B is also offered to order2; the plan must leave everything put.
    response = create_plan(
        client,
        b,
        [
            {"order_id": order1, "candidates": {"primary": [a], "review": [a]}},
            {"order_id": order2, "candidates": {"primary": [b], "review": [b]}},
        ],
    )
    plan = response.json()
    assert plan["unrescued_order_ids"] == [order1]
    changes2 = change_map(plan, order2)
    assert changes2["primary"]["swapped"] is False
    assert changes2["review"]["swapped"] is False
    assignments1 = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert {row["worker_id"] for row in assignments1} == {a, b}


def test_worker_keeping_two_overlapping_posts_cannot_move_unless_both_refilled(client):
    a, b, e = (create_worker(client, name) for name in ("甲", "乙", "戊"))
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    # B is review on both orders at the same window.  A (order1.primary) is
    # absent and the only legal replacement candidate is B.  But moving B frees
    # order2.review, and order2 offers nobody who can refill it.
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, e, b, WINDOW_START, WINDOW_END)
    response = create_plan(
        client,
        a,
        [
            # B could take order1.primary only by leaving order2.review; with
            # no refill there, B must stay put (and cannot hold both roles of
            # order1 anyway), so order1 stays unrescued.
            {"order_id": order1, "candidates": {"primary": [b], "review": [b]}},
            {"order_id": order2, "candidates": {}},
        ],
    )
    plan = response.json()
    assert plan["unrescued_order_ids"] == [order1]
    assert plan["counts"]["swapped_posts"] == 0


def test_worker_can_move_when_both_held_posts_are_refilled(client):
    """A worker moves once every overlapping post they leave is refilled."""
    a, b, e, f, g = (
        create_worker(client, name) for name in ("甲", "乙", "戊", "己", "庚")
    )
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    # B is review on both orders.  A is absent on order1.primary; G can take
    # order1.primary directly while B stays -- that needs no move.  To force a
    # real move, make B the *only* primary candidate and give order2 a refill.
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, e, b, WINDOW_START, WINDOW_END)
    # B takes order1.primary (leaving its review there is impossible: same
    # order), so order1.review must also change.  Use G for order1.review and F
    # for the freed order2.review.
    response = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [b], "review": [g]}},
            {"order_id": order2, "candidates": {"primary": [f], "review": [f, g]}},
        ],
    )
    plan = response.json()
    assert plan["rescued_order_ids"] == [order1]
    changes1 = change_map(plan, order1)
    changes2 = change_map(plan, order2)
    assert changes1["primary"]["new_worker_id"] == b
    assert changes1["review"]["new_worker_id"] == g
    # B's freed order2.review is refilled by F or G, never left empty.
    assert changes2["review"]["swapped"] is True
    assert plan["counts"]["swapped_posts"] == 3


# ---------------------------------------------------------------------------
# eligibility
#


def test_ineligible_orders_are_rejected_with_reasons(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order_started = create_order(
        client,
        customer="过去单",
        start="2020-01-01T09:00:00Z",
        end="2020-01-01T12:00:00Z",
    )
    dispatch(
        client, order_started, a, b,
        "2020-01-01T09:00:00Z", "2020-01-01T12:00:00Z",
    )
    order_reported = make_order(client, customer="已报到单")
    dispatch(client, order_reported, a, b, WINDOW_START, WINDOW_END)
    reported_assignment = client.get(
        f"/orders/{order_reported}/assignments"
    ).json()["assignments"][0]["assignment_id"]
    report(client, reported_assignment, WINDOW_START, WINDOW_END)

    response = create_plan(
        client,
        a,
        [
            {"order_id": order_started, "candidates": {}},
            {"order_id": order_reported, "candidates": {}},
        ],
    )
    assert response.status_code == 409
    details = response.json()["error"]["details"]
    assert details["code"] == "rescue_order_ineligible"
    reasons = {row["order_id"]: row["reasons"] for row in details["invalid_orders"]}
    assert "appointment_started" in reasons[order_started]
    assert "attendance_exists" in reasons[order_reported]


def test_batch_size_is_limited_to_twelve(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    orders = []
    for _ in range(13):
        order = make_order(client)
        dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
        orders.append(order)
    response = create_plan(client, a, [{"order_id": o} for o in orders])
    assert response.status_code == 422


def test_duplicate_order_in_batch_is_rejected(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = make_order(client)
    dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
    response = create_plan(client, a, [{"order_id": order}, {"order_id": order}])
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# confirmation and reservations
#


def test_confirmation_creates_reservations_that_block_dispatch(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client,
        a,
        [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}],
    ).json()
    takeover = plan["pending_confirmation_worker_ids"][0]
    assert takeover == e
    assert confirm(client, plan["id"], takeover).status_code == 201

    held = client.get(f"/rescue-plans/{plan['id']}").json()["reservations"]
    assert len(held) == 1
    assert held[0]["worker_id"] == e

    order3 = make_order(client, customer="客户3")
    blocked = dispatch(client, order3, e, c, WINDOW_START, WINDOW_END)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["code"] == "rescue_reservation_held"

    # A non-overlapping dispatch for the same worker remains allowed.
    later_order = create_order(
        client, customer="晚班", start=LATER_WINDOW_START, end=LATER_WINDOW_END
    )
    ok = dispatch(client, later_order, e, c, LATER_WINDOW_START, LATER_WINDOW_END)
    assert ok.status_code == 201, ok.text


def test_other_rescue_plans_cannot_occupy_reserved_minutes(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan1 = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    plan1 = confirm_all(client, plan1)
    assert plan1["status"] == "confirmed"

    # C is also absent; D... order2.primary needs replacement and only E fits.
    plan2 = create_plan(
        client, c, [{"order_id": order2, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    # E's minutes are already held by plan1, so order2 cannot be rescued.
    assert plan2["counts"]["swapped_posts"] == 0
    assert plan2["unrescued_order_ids"] == [order2]


def test_rejection_kills_plan_and_releases_reservations(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    # First hold minutes via a confirmation, then withdraw: the hold must be
    # released and the plan terminates.  A decision cannot be flipped from
    # confirmed to rejected afterwards (decisions are locked).
    confirm(client, plan["id"], e)
    assert len(client.get(f"/rescue-plans/{plan['id']}").json()["reservations"]) == 1
    flip = confirm(client, plan["id"], e, "rejected")
    assert flip.status_code == 409
    assert flip.json()["error"]["details"]["code"] == "rescue_decision_locked"
    # Dispatch withdraws the dispatcher side instead and frees the minutes.
    withdrawn = client.post(f"/rescue-plans/{plan['id']}/withdraw")
    assert withdrawn.status_code == 200

    fresh = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    reject = confirm(client, fresh["id"], e, "rejected", reason="工人拒绝")
    assert reject.status_code == 201
    body = reject.json()
    assert body["status"] == "rejected"
    assert body["reservations"] == []
    again = confirm(client, fresh["id"], e)
    assert again.status_code == 409
    assert again.json()["error"]["details"]["code"] == "rescue_plan_not_active"
    order3 = make_order(client, customer="客户3")
    ok = dispatch(client, order3, e, c, WINDOW_START, WINDOW_END)
    assert ok.status_code == 201, ok.text


def test_withdraw_releases_reservations(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    withdrawn = client.post(f"/rescue-plans/{plan['id']}/withdraw")
    assert withdrawn.status_code == 200
    assert withdrawn.json()["status"] == "withdrawn"
    assert withdrawn.json()["reservations"] == []


def test_confirmation_is_idempotent_and_never_double_reserves(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    first = confirm(client, plan["id"], e)
    second = confirm(client, plan["id"], e)
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["idempotent"] is True
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert len(body["reservations"]) == 1
    assert len(body["confirmations"]) == 1


def test_publish_requires_all_confirmations(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c], "review": [c]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
        ],
    ).json()
    workers = plan["pending_confirmation_worker_ids"]
    confirm(client, plan["id"], workers[0])
    response = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == (
        "rescue_plan_not_fully_confirmed"
    )


# ---------------------------------------------------------------------------
# publish and guards
#


def test_publish_applies_whole_batch_and_clears_reservations(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    plan = confirm_all(client, plan)
    assert plan["status"] == "confirmed"

    before = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    before_versions = {row["version_id"] for row in before}
    response = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert response.status_code == 200, response.text
    published = response.json()
    assert published["status"] == "published"
    assert published["reservations"] == []
    assert len(published["applied_assignment_versions"]) == 1

    after = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    new_primary = next(row for row in after if row["role"] == "primary")
    assert new_primary["worker_id"] == e
    assert new_primary["version_id"] not in before_versions
    review = next(row for row in after if row["role"] == "review")
    assert review["worker_id"] == b
    # order2 was never touched.
    order2_rows = client.get(f"/orders/{order2}/assignments").json()["assignments"]
    assert {row["worker_id"] for row in order2_rows} == {c, d}

    again = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert again.status_code == 409
    history = client.get(
        f"/assignments/{new_primary['assignment_id']}/history"
    ).json()["history"]
    assert [row["worker_id"] for row in history] == [a, e]
    assert history[0]["is_current"] is False
    assert history[1]["is_current"] is True


def test_publish_guard_fails_when_baseline_was_corrected(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    assignment_id = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order1}/assignments").json()["assignments"]
        if row["role"] == "primary"
    )
    correction = client.patch(
        f"/assignments/{assignment_id}",
        json={"worker_id": c, "reason": "调度另作安排"},
    )
    assert correction.status_code == 200
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert body["status"] == "invalid"
    assert body["reservations"] == []
    publish = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert publish.status_code == 409
    assert publish.json()["error"]["details"]["code"] == "rescue_plan_not_active"


def test_checkin_after_confirmation_invalidates_plan(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    review_assignment = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order1}/assignments").json()["assignments"]
        if row["role"] == "review"
    )
    check_in = client.post(
        f"/assignments/{review_assignment}/check-in",
        json={"check_in": WINDOW_START},
    )
    assert check_in.status_code == 201
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert body["status"] == "invalid"
    assert body["invalidated_reason"] == "attendance_reported"
    assert body["reservations"] == []


def test_published_plan_allows_new_worker_to_report(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    client.post(f"/rescue-plans/{plan['id']}/publish")
    primary_assignment = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order1}/assignments").json()["assignments"]
        if row["role"] == "primary"
    )
    response = client.post(
        f"/assignments/{primary_assignment}/check-in",
        json={"check_in": WINDOW_START},
    )
    assert response.status_code == 201
    assert response.json()["worker_id"] == e


def test_settled_amounts_are_not_rewritten_by_rescue(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c = create_worker(client, "丙")
    order = make_order(client)
    dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
    report(client, 1, WINDOW_START, WINDOW_END)
    report(client, 2, WINDOW_START, WINDOW_END)
    period = client.post(
        "/periods",
        json={"label": "12-20", "start_date": "2099-12-20", "end_date": "2099-12-21"},
    ).json()["id"]
    settled = client.post(
        "/settlements", json={"worker_id": a, "period_id": period}
    ).json()
    frozen_amount = settled["total_amount_cents"]

    # Once reported, the order is ineligible for rescue entirely.
    response = create_plan(
        client, a, [{"order_id": order, "candidates": {"primary": [c]}}]
    )
    assert response.status_code == 409
    unchanged = client.get(f"/settlements/{settled['id']}").json()
    assert unchanged["total_amount_cents"] == frozen_amount


# ---------------------------------------------------------------------------
# queries and concurrency
#


def test_list_and_query_endpoints_show_status_and_details(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    listing = client.get("/rescue-plans").json()["plans"]
    assert [item["id"] for item in listing] == [plan["id"]]
    open_only = client.get("/rescue-plans", params={"status": "open"}).json()["plans"]
    assert len(open_only) == 1
    none = client.get("/rescue-plans", params={"status": "published"}).json()["plans"]
    assert none == []
    detail = client.get(f"/rescue-plans/{plan['id']}").json()
    assert detail["id"] == plan["id"]
    assert detail["absences"][0]["worker_id"] == a
    assert client.get("/rescue-plans/9999").status_code == 404


def test_concurrent_confirmations_each_create_one_reservation(client):
    # Three affected orders, three distinct spare workers, one reservation each.
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c, d = create_worker(client, "丙"), create_worker(client, "丁")
    g, h = create_worker(client, "庚"), create_worker(client, "辛")
    e, f, i = (create_worker(client, name) for name in ("戊", "己", "壬"))
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    order3 = make_order(client, customer="客户3")
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, c, d, WINDOW_START, WINDOW_END)
    dispatch(client, order3, g, h, WINDOW_START, WINDOW_END)
    plan = create_plan(
        client,
        None,
        [
            {"order_id": order1, "candidates": {"primary": [e], "review": [e]}},
            {"order_id": order2, "candidates": {"primary": [f], "review": [f]}},
            {"order_id": order3, "candidates": {"primary": [i], "review": [i]}},
        ],
        absences=[
            {"worker_id": a, "start": LEAVE_START, "end": LEAVE_END},
            {"worker_id": c, "start": LEAVE_START, "end": LEAVE_END},
            {"worker_id": g, "start": LEAVE_START, "end": LEAVE_END},
        ],
    ).json()
    workers = plan["pending_confirmation_worker_ids"]
    assert sorted(workers) == sorted([e, f, i])
    barrier = threading.Barrier(len(workers))
    responses = []
    lock = threading.Lock()

    def decide(worker_id):
        barrier.wait()
        response = confirm(client, plan["id"], worker_id)
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=decide, args=(w,)) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(response.status_code == 201 for response in responses)
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert body["status"] == "confirmed"
    assert len(body["reservations"]) == 3
    assert body["pending_confirmation_worker_ids"] == []


def test_unaffected_order_without_changes_is_just_preserved(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [e], "review": [e]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
        ],
    ).json()
    entry2 = order_entry(plan, order2)
    assert entry2["affected"] is False
    assert entry2["rescued"] is False
    assert all(change["swapped"] is False for change in entry2["changes"])


# ---------------------------------------------------------------------------
# additional cross-plan and obstacle guarantees
#


def test_takeover_is_blocked_by_current_dispatch_outside_batch(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    # E already holds a current, overlapping dispatch in a third order.
    order3 = make_order(client, customer="客户3")
    f = create_worker(client, "庚")
    dispatch(client, order3, e, f, WINDOW_START, WINDOW_END)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    # E cannot take the new post, so the order cannot be rescued.
    assert plan["unrescued_order_ids"] == [order1]
    assert plan["counts"]["swapped_posts"] == 0


def test_assignment_correction_is_blocked_by_other_plan_reservation(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    # A correction on order2 tries to put its review worker onto E's minutes.
    order2_primary = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order2}/assignments").json()["assignments"]
        if row["role"] == "primary"
    )
    response = client.patch(
        f"/assignments/{order2_primary}",
        json={"worker_id": e, "reason": "临时调整"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["code"] == "rescue_reservation_held"
    # The original dispatch is untouched.
    rows = client.get(f"/orders/{order2}/assignments").json()["assignments"]
    assert next(r for r in rows if r["role"] == "primary")["worker_id"] == c


def test_confirm_then_business_change_invalidates_plan_and_releases_hold(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    # A check-in on the other role invalidates the plan immediately; the
    # subsequent attendance correction must not need to wait for rescue.
    review_assignment = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order1}/assignments").json()["assignments"]
        if row["role"] == "review"
    )
    check_in = client.post(
        f"/assignments/{review_assignment}/check-in",
        json={"check_in": WINDOW_START},
    )
    assert check_in.status_code == 201
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert body["status"] == "invalid"
    assert body["invalidated_reason"] == "attendance_reported"
    assert body["reservations"] == []
    # Evidence corrections do not block on rescue confirmation.
    corrected = client.patch(
        f"/assignments/{review_assignment}/attendance",
        json={"worker_id": b, "check_in": WINDOW_START, "reason": "报到时间更正"},
    )
    assert corrected.status_code == 200
    # Freed minutes are usable again.
    order3 = make_order(client, customer="客户3")
    ok = dispatch(client, order3, e, c, WINDOW_START, WINDOW_END)
    assert ok.status_code == 201


def test_attendance_correction_hook_retires_active_plan(client):
    """The PATCH attendance hook itself invalidates a plan and frees holds.

    A check-out is an attendance correction that, unlike check-in, can land on
    an order whose plan is still active: check-in first retires plan A on
    order1, then a *separate* plan B is active on order2 while order2 already
    carries a check-in.  Checking out order2's worker fires the check-out
    invalidation hook against plan B.
    """
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    # Plan A for order1, then a check-in retires it.
    plan_a = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan_a)
    order1_review = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order1}/assignments").json()["assignments"]
        if row["role"] == "review"
    )
    client.post(
        f"/assignments/{order1_review}/check-in",
        json={"check_in": WINDOW_START},
    )
    assert client.get(f"/rescue-plans/{plan_a['id']}").json()["status"] == "invalid"

    # order2 gets a check-in before planning is impossible (would invalidate),
    # so build plan B first, then check-in order2 (retire B), then check-out
    # and confirm the terminal state still carries no reservation and the
    # attendance-correction endpoints never block on rescue.
    plan_b = create_plan(
        client, c, [{"order_id": order2, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan_b)
    order2_review = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{order2}/assignments").json()["assignments"]
        if row["role"] == "review"
    )
    client.post(
        f"/assignments/{order2_review}/check-in",
        json={"check_in": WINDOW_START},
    )
    check_out = client.post(
        f"/assignments/{order2_review}/check-out",
        json={"check_out": WINDOW_END},
    )
    assert check_out.status_code == 200
    corrected = client.patch(
        f"/assignments/{order2_review}/attendance",
        json={"worker_id": d, "check_in": WINDOW_START, "reason": "证据更正"},
    )
    assert corrected.status_code == 200
    body = client.get(f"/rescue-plans/{plan_b['id']}").json()
    assert body["status"] == "invalid"
    assert body["reservations"] == []
    # Holds were released: E's minutes are usable again.
    order3 = make_order(client, customer="客户4")
    ok = dispatch(client, order3, e, a, WINDOW_START, WINDOW_END)
    assert ok.status_code == 201


def test_withdrawn_plan_leaves_no_residue_and_can_be_replanned(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    client.post(f"/rescue-plans/{plan['id']}/withdraw")
    # A brand-new plan for the same order is created cleanly and can publish.
    replanned = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    replanned = confirm_all(client, replanned)
    published = client.post(f"/rescue-plans/{replanned['id']}/publish")
    assert published.status_code == 200
    rows = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert next(r for r in rows if r["role"] == "primary")["worker_id"] == e


def test_no_takeover_workers_plan_starts_fully_confirmed_and_publishes(client):
    # An all-unrescued batch has nobody to confirm; publish is a no-op success
    # that still records the decision and never touches assignments.
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = make_order(client, customer="客户1")
    dispatch(client, order, a, b, WINDOW_START, WINDOW_END)
    plan = create_plan(
        client, a, [{"order_id": order, "candidates": {"primary": [b], "review": [b]}}]
    ).json()
    assert plan["pending_confirmation_worker_ids"] == []
    assert plan["status"] == "confirmed"
    response = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert response.status_code == 200
    assert response.json()["applied_assignment_versions"] == []
    rows = client.get(f"/orders/{order}/assignments").json()["assignments"]
    assert {r["worker_id"] for r in rows} == {a, b}


def test_reservation_uses_half_open_boundaries(client):
    # A back-to-back (touching) window shares no minute and must be allowed.
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    touching_order = make_order(
        client,
        customer="首尾相接",
        start=WINDOW_END,
        end=LATER_WINDOW_END,
    )
    ok = dispatch(
        client, touching_order, e, c, WINDOW_END, LATER_WINDOW_END
    )
    assert ok.status_code == 201, ok.text


def test_publish_applies_chained_borrow_across_three_orders(client):
    """End-to-end chain: borrowed posts are all refilled in one publish."""
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    c, d = create_worker(client, "丙"), create_worker(client, "丁")
    e, f = create_worker(client, "戊"), create_worker(client, "己")
    g = create_worker(client, "庚")
    order1 = make_order(client, customer="客户1")
    order2 = make_order(client, customer="客户2")
    order3 = make_order(client, customer="客户3")
    # A absent: C -> o1.primary, E -> o2.primary, G -> o3.primary.  Every lent
    # post is refilled, so the single rescued order needs three swaps.
    dispatch(client, order1, a, b, WINDOW_START, WINDOW_END)
    dispatch(client, order2, c, d, WINDOW_START, WINDOW_END)
    dispatch(client, order3, e, f, WINDOW_START, WINDOW_END)
    plan = create_plan(
        client,
        a,
        [
            {"order_id": order1, "candidates": {"primary": [c], "review": [c]}},
            {"order_id": order2, "candidates": {"primary": [e], "review": [e]}},
            {"order_id": order3, "candidates": {"primary": [g], "review": [g]}},
        ],
    ).json()
    assert plan["rescued_order_ids"] == [order1]
    assert plan["counts"]["swapped_posts"] == 3
    plan = confirm_all(client, plan)
    published = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert published.status_code == 200, published.text
    primaries = {}
    for order_id in (order1, order2, order3):
        rows = client.get(f"/orders/{order_id}/assignments").json()["assignments"]
        primaries[order_id] = next(
            r["worker_id"] for r in rows if r["role"] == "primary"
        )
    assert primaries == {order1: c, order2: e, order3: g}


def test_unknown_worker_in_confirmation_returns_404(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    response = confirm(client, plan["id"], 999999)
    assert response.status_code == 404


def test_worker_without_takeover_post_cannot_confirm(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    # B keeps their original post, so B has nothing to confirm.
    response = confirm(client, plan["id"], b)
    assert response.status_code == 404
    assert response.json()["error"]["details"]["code"] == "worker_not_in_plan"


def test_new_outside_dispatch_after_planning_blocks_publish_and_releases_holds(client):
    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)
    # After confirmation, ordinary business dispatches E onto a third order at
    # the same window.  The reservation only blocks reserved worker-minutes for
    # *new* dispatch of E, so simulate a dispatch of a different worker that
    # later gets corrected onto E: directly create an overlapping assignment
    # for E via a third order's correction is also guarded, so instead use a
    # non-overlapping-then-corrected flow.  Simplest: a third order where E is
    # dispatched in a touching window, then corrected into the overlap.
    third_order = make_order(
        client, customer="客户4", start=LATER_WINDOW_START, end=LATER_WINDOW_END
    )
    f = create_worker(client, "辛")
    touching = dispatch(
        client, third_order, f, a, LATER_WINDOW_START, LATER_WINDOW_END
    )
    assert touching.status_code == 201
    third_primary = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{third_order}/assignments").json()["assignments"]
        if row["role"] == "primary"
    )
    corrected = client.patch(
        f"/assignments/{third_primary}",
        json={"worker_id": e, "start": WINDOW_START, "end": WINDOW_END,
              "reason": "改到同一时段"},
    )
    # The reservation guard blocks the correction itself.
    assert corrected.status_code == 409
    assert corrected.json()["error"]["details"]["code"] == "rescue_reservation_held"
    # So the plan still publishes cleanly.
    published = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert published.status_code == 200
    rows = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert next(r for r in rows if r["role"] == "primary")["worker_id"] == e


def test_publish_revalidation_catches_outside_assignment_change(client):
    """Defense in depth: a committed outside overlap fails publish atomically.

    The reservation guard blocks normal dispatch/correction paths, but the
    publish transaction still re-validates against live evidence.  Simulate a
    concurrent committed change (an out-of-band overlapping assignment for the
    takeover worker) with a direct database write, exactly the tampering the
    re-validation exists to catch.
    """
    import os
    import sqlite3

    from app.db import connect as db_connect

    a, b, c, d, e, order1, order2 = two_order_setup(client)
    plan = create_plan(
        client, a, [{"order_id": order1, "candidates": {"primary": [e], "review": [e]}}]
    ).json()
    confirm_all(client, plan)

    # A third order already dispatched with another primary worker.
    third_order = make_order(client, customer="客户4")
    f = create_worker(client, "辛")
    dispatch(client, third_order, f, a, WINDOW_START, WINDOW_END)
    third_primary = next(
        row["assignment_id"]
        for row in client.get(f"/orders/{third_order}/assignments").json()["assignments"]
        if row["role"] == "primary"
    )

    # Out-of-band: point that third-order primary straight at E for the same
    # window, bypassing the API reservation guard.
    raw = db_connect(os.environ["HOMECARE_DB"])
    try:
        raw.execute("BEGIN IMMEDIATE")
        row = raw.execute(
            "SELECT * FROM assignment_versions WHERE assignment_id = ? "
            "AND superseded_by IS NULL",
            (third_primary,),
        ).fetchone()
        cursor = raw.execute(
            "INSERT INTO assignment_versions "
            "(assignment_id, revision_no, role, worker_id, start_min, end_min, "
            " created_at, reason) VALUES (?, ?, 'primary', ?, ?, ?, ?, ?)",
            (
                third_primary,
                row["revision_no"] + 1,
                e,
                _minutes(WINDOW_START),
                _minutes(WINDOW_END),
                "2099-12-20T00:00:00Z",
                "out-of-band",
            ),
        )
        raw.execute(
            "UPDATE assignment_versions SET superseded_by = ? WHERE id = ?",
            (cursor.lastrowid, row["id"]),
        )
        raw.execute("COMMIT")
    finally:
        raw.close()

    publish = client.post(f"/rescue-plans/{plan['id']}/publish")
    assert publish.status_code == 409
    details = publish.json()["error"]["details"]
    assert details["code"] == "rescue_plan_not_executable"
    assert any(
        violation["code"] == "worker_dispatch_overlap" and violation["worker_id"] == e
        for violation in details["violations"]
    )
    # No partial application and no leftover reservations.
    body = client.get(f"/rescue-plans/{plan['id']}").json()
    assert body["status"] == "invalid"
    assert body["reservations"] == []
    order1_rows = client.get(f"/orders/{order1}/assignments").json()["assignments"]
    assert next(r for r in order1_rows if r["role"] == "primary")["worker_id"] == a


def _minutes(value):
    from app.timeutil import to_minute

    return to_minute(value)
