"""End-to-end drill: shrink while rendering, expand again, late old pod, failures.

Run against a live server::

    python tools/drill_check.py http://127.0.0.1:5000

The script only uses the standard library so it can run outside the container.
It asserts the behaviour required by the drill brief and exits non-zero on the
first violated expectation.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:5000"
failures = 0


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def check(label: str, condition: bool, detail: object = "") -> None:
    global failures
    if condition:
        print(f"  PASS  {label}")
    else:
        failures += 1
        print(f"  FAIL  {label}  {detail}")


def state() -> dict:
    status, body = call("GET", "/api/state")
    assert status == 200, (status, body)
    return body


def pod_by_index(snap: dict, index: int, states=("running", "terminating")) -> dict | None:
    matches = [p for p in snap["pods"] if p["index"] == index and p["state"] in states]
    return matches[0] if matches else None


def deliver(pod_id: str) -> tuple[int, dict]:
    return call("POST", f"/api/pods/{pod_id}/deliver", {})


def main() -> int:
    print(f"drill target: {BASE}")

    print("\n[0] reset to 6 tiles")
    status, body = call("POST", "/api/reset", {"total": 6})
    snap = body["state"]
    check("reset ok", status == 200, body)
    check("total is 6", snap["total"] == 6, snap["total"])
    check("two lowest tiles dispatched", sorted(p["index"] for p in snap["pods"] if p["state"] == "running") == [0, 1], snap["pods"])
    check("occupied 2/2", snap["stats"]["occupied"] == 2, snap["stats"])

    print("\n[1] render and deliver 0 and 1")
    for index in (0, 1):
        pod = pod_by_index(snap, index)
        status, body = deliver(pod["id"])
        snap = body["state"]
        check(f"tile {index} delivered", status == 200 and body["ok"], body)
        check(f"tile {index} delivery keeps slot", snap["stats"]["occupied"] == 2, snap["stats"])
    check("two artifacts listed", sorted(a["index"] for a in snap["artifacts"]) == [0, 1], snap["artifacts"])

    print("\n[2] exit 0 and 1, slots refill with 2 and 3")
    for index, expected_new in ((0, 2), (1, 3)):
        pod = pod_by_index(snap, index)
        call("POST", f"/api/pods/{pod['id']}/exit", {})
        status, body = call("POST", f"/api/pods/{pod['id']}/finish-exit", {})
        snap = body["state"]
        check(
            f"pod {index} exited, tile {expected_new} dispatched",
            pod_by_index(snap, expected_new) is not None,
            snap["pods"],
        )
    check("live pods are 2 and 3", sorted(p["index"] for p in snap["pods"] if p["state"] == "running") == [2, 3], snap["pods"])

    print("\n[3] deliver tiles 2 and 3 mid-render")
    for index in (2, 3):
        status, body = deliver(pod_by_index(snap, index)["id"])
        snap = body["state"]
        check(f"tile {index} delivered", status == 200 and body["ok"], body)
    check("four artifacts listed", sorted(a["index"] for a in snap["artifacts"]) == [0, 1, 2, 3], snap["artifacts"])

    print("\n[4] shrink to 3 while rendering")
    status, body = call("POST", "/api/total", {"total": 3})
    snap = body["state"]
    check("shrink ok", status == 200 and body["ok"], body)
    check("scope is 0-2", snap["scope"] == {"from": 0, "to": 2}, snap["scope"])
    check("in-scope artifacts kept", sorted(a["index"] for a in snap["artifacts"]) == [0, 1, 2], snap["artifacts"])
    check("tile 3 artifact withdrawn", [r["index"] for r in snap["revoked"]] == [3], snap["revoked"])
    check("tile 3 pod terminating", pod_by_index(snap, 3)["state"] == "terminating", snap["pods"])
    check("terminating pod still occupies", snap["stats"]["occupied"] == 2, snap["stats"])
    check("tile 3 task not completed", snap["out_of_scope_tiles"][0]["completed"] is False, snap["out_of_scope_tiles"])

    old_pod = pod_by_index(snap, 3)["id"]

    print("\n[5] old out-of-scope pod tries to deliver (rejected)")
    status, body = deliver(old_pod)
    check("late delivery rejected", status == 409 and body["ok"] is False, body)
    check("artifact list unchanged", len(body["state"]["artifacts"]) == 3, body["state"]["artifacts"])

    print("\n[6] expand back to 6")
    status, body = call("POST", "/api/total", {"total": 6})
    snap = body["state"]
    check("expand ok", status == 200 and body["ok"], body)
    tiles = {t["index"]: t for t in snap["tiles"]}
    check("restored tiles bumped to epoch 2", all(tiles[i]["epoch"] == 2 for i in (3, 4, 5)), tiles)
    check("restored tile 3 is not completed", tiles[3]["completed"] is False, tiles[3])
    check("no same-index replacement while old pod terminating", pod_by_index(snap, 3)["id"] == old_pod, snap["pods"])
    check("slot cap still holds", snap["stats"]["occupied"] == 2, snap["stats"])

    print("\n[7] late delivery from old pod after expand (still rejected)")
    status, body = deliver(old_pod)
    check("stale epoch rejected", status == 409 and "轮" in body["message"], body)
    check("artifact list still three", len(body["state"]["artifacts"]) == 3, body["state"]["artifacts"])

    print("\n[8] old pod exits, tile 3 is replenished")
    call("POST", f"/api/pods/{old_pod}/exit", {})
    status, body = call("POST", f"/api/pods/{old_pod}/finish-exit", {})
    snap = body["state"]
    replacement = pod_by_index(snap, 3)
    check("replacement dispatched", replacement is not None, snap["pods"])
    check("replacement is epoch 2", replacement and replacement["epoch"] == 2, replacement)
    check("replacement has new id", replacement and replacement["id"] != old_pod, replacement)

    print("\n[9] replacement delivers, old pod stays rejected")
    status, body = deliver(replacement["id"])
    snap = body["state"]
    check("new artifact accepted", status == 200 and body["ok"], body)
    check("artifact is epoch 2", [a for a in snap["artifacts"] if a["index"] == 3][0]["epoch"] == 2, snap["artifacts"])
    status, body = deliver(old_pod)
    check("old pod can never deliver", status in (404, 409) and body["ok"] is False, body)
    check("still exactly four artifacts", len(body["state"]["artifacts"]) == 4, body["state"]["artifacts"] if status == 200 else "")

    failure_drill()

    print(f"\n{'FAILED' if failures else 'ALL CHECKS PASSED'} ({failures} failure(s))")
    return 1 if failures else 0


def fail(pod_id: str) -> tuple[int, dict]:
    return call("POST", f"/api/pods/{pod_id}/fail", {})


def failure_drill() -> None:
    print("\n[10] reset to 6, deliver tile 0, fail tile 1 once")
    status, body = call("POST", "/api/reset", {"total": 6})
    snap = body["state"]
    check("reset ok", status == 200, body)
    status, body = deliver(pod_by_index(snap, 0)["id"])
    snap = body["state"]
    check("tile 0 delivered", status == 200 and body["ok"], body)

    pod1 = pod_by_index(snap, 1)
    status, body = fail(pod1["id"])
    snap = body["state"]
    check("failure accepted", status == 200 and body["ok"], body)
    check("failure counted once", snap["tiles"][1]["failures"] == 1, snap["tiles"][1])
    check("failed pod terminating", pod_by_index(snap, 1)["state"] == "terminating", snap["pods"])
    check("failed pod still holds slot", snap["stats"]["occupied"] == 2, snap["stats"])
    check("ordinary exit not counted as failure", snap["tiles"][0]["failures"] == 0, snap["tiles"][0])

    status, body = fail(pod1["id"])
    check("same pod re-report rejected", status == 409 and body["ok"] is False, body)
    check("still one failure", body["state"]["tiles"][1]["failures"] == 1, body["state"]["tiles"][1])

    call("POST", f"/api/pods/{pod1['id']}/finish-exit", {})
    status, body = call("GET", "/api/state")
    snap = body
    replacement = pod_by_index(snap, 1)
    check("tile 1 retried after exit", replacement is not None and replacement["attempt"] == 2, snap["pods"])

    print("\n[11] second failure stops only tile 1, other tiles keep dispatching")
    status, body = fail(replacement["id"])
    snap = body["state"]
    check("second failure stops the tile", body["ok"] and snap["tiles"][1]["stopped"], body)
    check("batch still running", snap["batch"]["state"] == "running", snap["batch"])
    check("stopped tile listed", snap["stats"]["stopped_tiles"] == 1, snap["stats"])
    call("POST", f"/api/pods/{replacement['id']}/finish-exit", {})
    status, body = call("GET", "/api/state")
    snap = body
    check("tile 1 never dispatched again", pod_by_index(snap, 1) is None, snap["pods"])
    check("tile 2 dispatched instead", pod_by_index(snap, 2) is not None, snap["pods"])
    check("tile 1 task shows stopped", snap["tiles"][1]["state"] == "stopped", snap["tiles"][1])

    print("\n[12] two stopped tiles stop the whole batch")
    pod2 = pod_by_index(snap, 2)
    fail(pod2["id"])
    call("POST", f"/api/pods/{pod2['id']}/finish-exit", {})
    status, body = call("GET", "/api/state")
    snap = body
    pod2b = pod_by_index(snap, 2)
    status, body = fail(pod2b["id"])
    snap = body["state"]
    check("batch winding down", snap["batch"]["state"] == "winding_down", snap["batch"])
    check("both triggering tiles listed", snap["batch"]["stop_indices"] == [1, 2], snap["batch"])
    check("other running pods terminating", all(p["state"] != "running" for p in snap["pods"]), snap["pods"])
    check("delivered artifact preserved", [a["index"] for a in snap["artifacts"]] == [0], snap["artifacts"])
    check("tile 0 still completed", snap["tiles"][0]["completed"] is True, snap["tiles"][0])

    print("\n[13] only finish-exit and reset remain while winding down")
    pod0 = pod_by_index(snap, 0, states=("terminating",))
    status, body = deliver(pod0["id"])
    check("deliver blocked", status == 409, body)
    status, body = call("POST", f"/api/pods/{pod0['id']}/exit", {})
    check("request exit blocked", status == 409, body)
    status, body = call("POST", "/api/total", {"total": 6})
    check("total change blocked", status == 409, body)
    status, body = fail(pod0["id"])
    check("more failures blocked", status == 409, body)
    status, body = call("POST", f"/api/reset", {"total": 6})
    check("reset still works", status == 200, body)
    check("reset clears batch state", body["state"]["batch"]["state"] == "running", body["state"]["batch"])

    print("\n[14] rebuild the stopped batch and wind it all the way down")
    call("POST", "/api/reset", {"total": 6})
    status, body = call("GET", "/api/state")
    snap = body
    deliver(pod_by_index(snap, 0)["id"])
    # stop tile 1
    for _ in range(2):
        status, body = call("GET", "/api/state")
        pod = pod_by_index(body, 1)
        fail(pod["id"])
        call("POST", f"/api/pods/{pod['id']}/finish-exit", {})
    status, body = call("GET", "/api/state")
    snap = body
    check("tile 1 stopped again", snap["tiles"][1]["stopped"], snap["tiles"][1])
    # stop tile 2 -> batch stop
    pod2 = pod_by_index(snap, 2)
    fail(pod2["id"])
    call("POST", f"/api/pods/{pod2['id']}/finish-exit", {})
    status, body = call("GET", "/api/state")
    pod2b = pod_by_index(body, 2)
    status, body = fail(pod2b["id"])
    check("batch winding down again", body["state"]["batch"]["state"] == "winding_down", body["state"]["batch"])

    guard = 0
    while True:
        status, body = call("GET", "/api/state")
        snap = body
        if snap["batch"]["state"] != "winding_down" or guard > 10:
            break
        terminating = [p for p in snap["pods"] if p["state"] == "terminating"]
        if not terminating:
            break
        call("POST", f"/api/pods/{terminating[0]['id']}/finish-exit", {})
        guard += 1
    check("batch failed after last pod exited", snap["batch"]["state"] == "failed", snap["batch"])
    check("failure label shown", "失败" in snap["batch"]["state_label"], snap["batch"])
    check("artifacts kept after failure", [a["index"] for a in snap["artifacts"]] == [0], snap["artifacts"])
    check("no slots occupied", snap["stats"]["occupied"] == 0, snap["stats"])
    check("triggering tiles remembered", snap["batch"]["stop_indices"] == [1, 2], snap["batch"])
    status, body = call("POST", "/api/total", {"total": 4})
    check("scope change still blocked after failure", status == 409, body)
    status, body = call("GET", "/api/state")
    check("results still readable after failure", status == 200 and len(body["artifacts"]) == 1, body["artifacts"])
    status, body = call("POST", "/api/reset", {"total": 4})
    check("reset from failed state", status == 200 and body["state"]["batch"]["state"] == "running", body)



if __name__ == "__main__":
    sys.exit(main())
