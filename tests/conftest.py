import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMECARE_DB", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def create_worker(client, name):
    response = client.post("/workers", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def create_order(
    client,
    customer="客户A",
    start="2026-11-02T09:00:00Z",
    end="2026-11-02T12:00:00Z",
    primary=60,
    review=20,
):
    response = client.post(
        "/orders",
        json={
            "customer": customer,
            "start": start,
            "end": end,
            "primary_price_cents_per_minute": primary,
            "review_price_cents_per_minute": review,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def dispatch(client, order_id, primary_id, review_id, start, end):
    return client.post(
        f"/orders/{order_id}/dispatch",
        json={
            "primary": {
                "role": "primary",
                "worker_id": primary_id,
                "start": start,
                "end": end,
            },
            "review": {
                "role": "review",
                "worker_id": review_id,
                "start": start,
                "end": end,
            },
        },
    )


def report(client, assignment_id, check_in, check_out):
    first = client.post(
        f"/assignments/{assignment_id}/check-in", json={"check_in": check_in}
    )
    assert first.status_code == 201, first.text
    second = client.post(
        f"/assignments/{assignment_id}/check-out", json={"check_out": check_out}
    )
    assert second.status_code == 200, second.text


def create_period(client, label, start_date, end_date):
    response = client.post(
        "/periods",
        json={"label": label, "start_date": start_date, "end_date": end_date},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]
