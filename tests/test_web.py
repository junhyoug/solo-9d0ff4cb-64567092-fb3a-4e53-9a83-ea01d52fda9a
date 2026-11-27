from __future__ import annotations

import pytest

import app as app_module
from simulator import Simulator


@pytest.fixture()
def client(monkeypatch):
    fresh = Simulator(total=4)
    monkeypatch.setattr(app_module, "simulator", fresh)
    app_module.app.config.update(TESTING=True)
    with app_module.app.test_client() as test_client:
        yield test_client, fresh


def test_index_page_renders(client):
    test_client, _ = client
    resp = test_client.get("/")
    assert resp.status_code == 200
    assert "切片交付演练" in resp.get_data(as_text=True)


def test_state_endpoint_shape(client):
    test_client, _ = client
    data = test_client.get("/api/state").get_json()
    assert data["total"] == 4
    assert data["max_slots"] == 2
    assert data["stats"]["occupied"] == 2
    assert [t["index"] for t in data["tiles"]] == [0, 1, 2, 3]


def test_total_endpoint_shrinks_and_expands(client):
    test_client, sim = client
    resp = test_client.post("/api/total", json={"total": 1})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["state"]["total"] == 1
    assert body["state"]["stats"]["terminating_pods"] >= 1

    resp = test_client.post("/api/total", json={"total": 3})
    body = resp.get_json()
    assert body["state"]["total"] == 3
    assert body["state"]["tiles"][0]["epoch"] == 1, "tile 0 never left scope"
    assert body["state"]["tiles"][1]["epoch"] == 2, "restored tile queued again"


def test_total_endpoint_rejects_bad_input(client):
    test_client, _ = client
    for payload in ({"total": -1}, {"total": 500}, {"total": "abc"}, {}):
        resp = test_client.post("/api/total", json=payload)
        assert resp.status_code == 400, payload
        assert resp.get_json()["ok"] is False


def test_pod_actions_over_http(client):
    test_client, sim = client
    pod_id = next(p.id for p in sim.pods if p.index == 0)

    resp = test_client.post(f"/api/pods/{pod_id}/deliver", json={"name": "sample.png"})
    assert resp.status_code == 200
    assert resp.get_json()["state"]["artifacts"][0]["name"] == "sample.png"

    resp = test_client.post(f"/api/pods/{pod_id}/exit", json={})
    assert resp.status_code == 200
    assert resp.get_json()["state"]["stats"]["terminating_pods"] == 1

    resp = test_client.post(f"/api/pods/{pod_id}/finish-exit", json={})
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["state"]["stats"]["occupied"] == 2
    assert any(p["index"] == 2 for p in body["state"]["pods"] if p["state"] == "running")


def test_unknown_pod_returns_404(client):
    test_client, _ = client
    resp = test_client.post("/api/pods/nope/deliver", json={})
    assert resp.status_code == 404


def test_reset_endpoint(client):
    test_client, sim = client
    test_client.post("/api/total", json={"total": 8})
    resp = test_client.post("/api/reset", json={"total": 3})
    body = resp.get_json()
    assert body["state"]["total"] == 3
    assert body["state"]["stats"]["accepted"] == 0
    assert len(body["state"]["events"]) >= 1


def test_healthz(client):
    test_client, _ = client
    assert test_client.get("/healthz").get_json() == {"status": "ok"}


def test_fail_endpoint_marks_failure_and_keeps_slot(client):
    test_client, sim = client
    pod_id = next(p.id for p in sim.pods if p.index == 0)
    resp = test_client.post(f"/api/pods/{pod_id}/fail", json={})
    body = resp.get_json()
    assert resp.status_code == 200 and body["ok"] is True
    assert body["state"]["tiles"][0]["failures"] == 1
    assert body["state"]["stats"]["occupied"] == 2, "failed pod still holds its slot"
    assert body["state"]["stats"]["terminating_pods"] == 1
    assert body["state"]["batch"]["state"] == "running"

    # same pod re-report is not counted twice
    resp = test_client.post(f"/api/pods/{pod_id}/fail", json={})
    assert resp.status_code == 409
    assert resp.get_json()["state"]["tiles"][0]["failures"] == 1


def test_fail_endpoint_batches_then_locks_writes(client):
    test_client, sim = client
    # tile 0 fails twice -> stopped
    pod0 = next(p.id for p in sim.pods if p.index == 0)
    test_client.post(f"/api/pods/{pod0}/fail", json={})
    test_client.post(f"/api/pods/{pod0}/finish-exit", json={})
    pod0b = next(p.id for p in sim.pods if p.index == 0 and p.state == "running")
    test_client.post(f"/api/pods/{pod0b}/fail", json={})
    test_client.post(f"/api/pods/{pod0b}/finish-exit", json={})

    # tile 1 fails twice -> second stopped tile stops batch
    pod1 = next(p.id for p in sim.pods if p.index == 1 and p.state == "running")
    test_client.post(f"/api/pods/{pod1}/fail", json={})
    test_client.post(f"/api/pods/{pod1}/finish-exit", json={})
    pod1b = next(p.id for p in sim.pods if p.index == 1 and p.state == "running")
    body = test_client.post(f"/api/pods/{pod1b}/fail", json={}).get_json()
    assert body["state"]["batch"]["state"] == "winding_down"
    assert body["state"]["batch"]["stop_indices"] == [0, 1]

    resp = test_client.post("/api/total", json={"total": 3})
    assert resp.status_code == 409
    assert resp.get_json()["state"]["batch"]["state"] == "winding_down"
