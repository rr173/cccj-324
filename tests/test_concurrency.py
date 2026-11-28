"""Evidence pinning under concurrent corrections."""

import threading

import pytest

from conftest import create_order, create_worker, dispatch, report


def setup(client):
    a, b = create_worker(client, "甲"), create_worker(client, "乙")
    order = create_order(client, start="2026-11-02T09:00:00Z", end="2026-11-02T12:00:00Z")
    dispatch(client, order, a, b, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 1, "2026-11-02T09:00:00Z", "2026-11-02T12:00:00Z")
    report(client, 2, "2026-11-02T09:30:00Z", "2026-11-02T12:00:00Z")
    period = client.post(
        "/periods",
        json={"label": "11-02", "start_date": "2026-11-02", "end_date": "2026-11-03"},
    ).json()["id"]
    return a, b, order, period


def test_concurrent_correction_and_settlement_are_serialised(client):
    """Settlement must pin one complete evidence state, never a torn read."""
    a, b, order, period = setup(client)

    barrier = threading.Barrier(2)
    results = {}

    def settle():
        barrier.wait()
        results["settlement"] = client.post(
            "/settlements", json={"worker_id": a, "period_id": period}
        )

    def correct():
        barrier.wait()
        results["correction"] = client.patch(
            "/assignments/2/attendance",
            json={
                "worker_id": b,
                "check_in": "2026-11-02T09:00:00Z",
                "reason": "并发更正",
            },
        )

    threads = [threading.Thread(target=settle), threading.Thread(target=correct)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    settlement = results["settlement"].json()
    correction = results["correction"].json()

    # The settlement snapshot must match exactly one of the two evidence
    # versions -- whichever transaction committed first -- with no mixture.
    version = settlement["evidence"]["version"]
    assert version in {correction["evidence_version"] - 1, correction["evidence_version"]}
    review_row = [
        row
        for row in settlement["evidence"]["snapshot"]["attendance_versions"]
        if row["assignment_id"] == 2
    ]
    assert len(review_row) == 1  # snapshot only stores current rows
    if version == correction["evidence_version"]:
        # Settlement saw the correction: it is paid from 09:00.
        assert settlement["total_minutes"] == 180
        assert settlement["sources"][0]["start"] == "2026-11-02T09:00:00Z"
    else:
        # Settlement ran first: it froze the old 150-minute value.
        assert settlement["total_minutes"] == 150
        after = client.get(f"/settlements/{settlement['id']}").json()
        assert after["total_amount_cents"] == 150 * 60


def test_repeated_concurrent_settlements_only_one_wins(client):
    a, b, order, period = setup(client)
    barrier = threading.Barrier(4)
    responses = []
    lock = threading.Lock()

    def settle():
        barrier.wait()
        response = client.post(
            "/settlements", json={"worker_id": a, "period_id": period}
        )
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=settle) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    created = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 409]
    assert len(created) == 1
    assert len(rejected) == 3
    settlement_id = created[0].json()["id"]
    for response in rejected:
        assert response.json()["error"]["details"]["settlement_id"] == settlement_id
