from __future__ import annotations

import pytest

from simulator import MAX_SLOTS, NotFoundError, Simulator, ValidationError


def live(state: Simulator) -> list:
    return [p for p in state.pods if p.state in ("running", "terminating")]


def tile(state: Simulator, index: int):
    return next(t for t in state.tiles if t.index == index)


def pod_for(state: Simulator, index: int, only_live: bool = True):
    matches = [
        p for p in state.pods
        if p.index == index and (not only_live or p.state in ("running", "terminating"))
    ]
    assert len(matches) == 1, [p.id for p in matches]
    return matches[0]


def test_initial_dispatch_fills_two_lowest_tiles():
    sim = Simulator(total=6)
    assert [p.index for p in live(sim)] == [0, 1]
    assert len(live(sim)) == MAX_SLOTS
    assert sim.snapshot()["tiles"][0]["state"] == "running"


def test_delivery_does_not_release_slot_and_exit_frees_it():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    assert len(live(sim)) == 2, "delivery must keep the slot"
    assert [a["index"] for a in sim.artifacts] == [0]

    sim.request_exit(pod_for(sim, 0).id)
    assert len(live(sim)) == 2, "terminating pod still occupies a slot"
    assert len(sim.artifacts) == 1, "delivered artifact survives the exit"

    result = sim.finish_exit(pod_for(sim, 0, only_live=False).id)
    assert result.ok
    assert [p.index for p in live(sim)] == [1, 2]


def test_shrink_keeps_in_scope_and_revokes_out_of_scope():
    sim = Simulator(total=6)
    sim.deliver(pod_for(sim, 0).id)
    sim.deliver(pod_for(sim, 1).id)
    sim.request_exit(pod_for(sim, 0).id)
    sim.finish_exit(pod_for(sim, 0, only_live=False).id)
    # now 1 and 2 run; deliver 1 already done, deliver 2
    sim.deliver(pod_for(sim, 2).id)
    assert sorted(a["index"] for a in sim.artifacts) == [0, 1, 2]

    sim.set_total(2)
    assert sim.total == 2
    assert sorted(a["index"] for a in sim.artifacts) == [0, 1], "in-scope artifacts kept"
    assert [r["index"] for r in sim.revoked] == [2], "out-of-scope artifact withdrawn"
    assert all(not t.in_scope for t in sim.tiles[2:])
    assert tile(sim, 0).completed and tile(sim, 1).completed


def test_shrink_terminates_out_of_scope_pods_even_when_completed():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    sim.deliver(pod_for(sim, 1).id)
    pod1 = pod_for(sim, 1)
    assert pod1.state == "running"

    sim.set_total(1)
    assert pod1.state == "terminating", "completed but out-of-scope pod still asked to exit"
    assert pod1 in live(sim)
    assert tile(sim, 1).completed is False, "out-of-scope completion is retracted"
    assert [a["index"] for a in sim.artifacts] == [0]
    assert [r["index"] for r in sim.revoked] == [1]


def test_expand_reopens_tiles_and_requires_old_pod_exit_first():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    sim.deliver(pod_for(sim, 1).id)
    old0 = pod_for(sim, 0)
    old1 = pod_for(sim, 1)

    sim.set_total(0)  # everything out of scope, both pods terminating
    assert old0.state == "terminating" and old1.state == "terminating"
    assert tile(sim, 0).epoch == 1

    sim.set_total(4)  # expand again
    assert tile(sim, 0).epoch == 2, "restored tile bumped to a new epoch"
    assert tile(sim, 1).epoch == 2
    assert tile(sim, 2).epoch == 2, "every restored tile is queued again"
    assert tile(sim, 0).completed is False
    assert live(sim) == [old0, old1], "no same-index replacement while old pod terminating"

    # old pod that delivered long ago is now stale for tile 0
    late = sim.deliver(old0.id)
    assert late.ok is False and "不入清单" in late.message
    assert sim.artifacts == []

    sim.finish_exit(old0.id)
    replacement = pod_for(sim, 0)
    assert replacement.epoch == 2 and replacement.id != old0.id

    sim.deliver(replacement.id)
    assert [a["index"] for a in sim.artifacts] == [0]
    assert sim.artifacts[0]["epoch"] == 2

    # old pod can never deliver again
    assert sim.deliver(old0.id).ok is False
    assert len(sim.artifacts) == 1


def test_out_of_scope_pod_delivery_rejected_before_expand():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    sim.set_total(0)  # pod0 now out of scope and terminating
    result = sim.deliver(pod0.id)
    assert result.ok is False
    assert "不入清单" in result.message
    assert sim.artifacts == []


def test_new_tiles_beyond_old_max_are_dispatched_on_expand():
    sim = Simulator(total=2)
    sim.deliver(pod_for(sim, 0).id)
    sim.request_exit(pod_for(sim, 0).id)
    sim.finish_exit(pod_for(sim, 0, only_live=False).id)
    # slots: 1 running, 2 dispatched
    sim.set_total(5)
    assert [t.index for t in sim.tiles] == [0, 1, 2, 3, 4]
    assert len(live(sim)) == MAX_SLOTS


def test_slot_cap_and_earliest_tile_priority():
    sim = Simulator(total=10)
    assert len(live(sim)) == MAX_SLOTS
    for _ in range(6):
        pod = live(sim)[0]
        sim.deliver(pod.id)
        sim.request_exit(pod.id)
        sim.finish_exit(pod.id)
    assert len(live(sim)) == MAX_SLOTS
    assert sorted(p.index for p in live(sim)) == [6, 7], "dispatch always takes the earliest waiting tile"


def test_pod_states_and_labels_consistent_with_snapshot():
    sim = Simulator(total=4)
    snap = sim.snapshot()
    assert snap["stats"]["occupied"] == 2
    assert [t["state"] for t in snap["tiles"][:2]] == ["running", "running"]
    assert [t["state"] for t in snap["tiles"][2:]] == ["pending", "pending"]


def test_validation_and_not_found():
    sim = Simulator(total=3)
    with pytest.raises(ValidationError):
        sim.set_total(-1)
    with pytest.raises(ValidationError):
        sim.set_total(101)
    with pytest.raises(ValidationError):
        sim.set_total("3")
    with pytest.raises(NotFoundError):
        sim.deliver("tile-9999-e1-a1")


def test_zero_total_then_expand():
    sim = Simulator(total=2)
    sim.set_total(0)
    assert sim.total == 0
    assert all(not t.in_scope for t in sim.tiles)
    assert all(p.state == "terminating" for p in live(sim))
    for pod in live(sim):
        sim.finish_exit(pod.id)
    assert live(sim) == []
    sim.set_total(3)
    assert [t.epoch for t in sim.tiles] == [2, 2, 1]
    assert len(live(sim)) == MAX_SLOTS


def test_expand_only_redispatch_waits_for_terminating_old_pod():
    sim = Simulator(total=3)
    pod0 = pod_for(sim, 0)
    sim.deliver(pod0.id)
    sim.request_exit(pod0.id)
    sim.finish_exit(pod0.id)  # tile 2 dispatched, pods on 1 and 2
    assert sorted(p.index for p in live(sim)) == [1, 2]

    assert sim.set_total(3).kind == "info"  # no-op total change

    sim.request_exit(pod_for(sim, 1).id)
    assert len(live(sim)) == 2, "terminating pod 1 and running pod 2 still hold slots"

    # Shrinking to 1 puts the terminating pod 1 and running pod 2 out of scope.
    # Pod 2 exits on request; pod 1 was already terminating and keeps holding.
    sim.set_total(1)
    assert pod_for(sim, 1).state == "terminating"
    assert pod_for(sim, 2).state == "terminating"
    assert len(live(sim)) == 2, "both out-of-scope pods still hold slots while terminating"


def test_rejected_delivery_does_not_consume_completion():
    sim = Simulator(total=2)
    mid = pod_for(sim, 0)
    sim.request_exit(mid.id)
    result = sim.deliver(mid.id)
    assert result.ok is False
    assert tile(sim, 0).completed is False
    assert sim.artifacts == []
    sim.finish_exit(mid.id)
    replacement = pod_for(sim, 0)
    assert sim.deliver(replacement.id).ok is True
    assert len(sim.artifacts) == 1


def test_duplicate_delivery_is_rejected_but_keeps_original():
    sim = Simulator(total=2)
    pod = pod_for(sim, 0)
    assert sim.deliver(pod.id).ok is True
    second = sim.deliver(pod.id)
    assert second.ok is False
    assert len(sim.artifacts) == 1


def test_finish_exit_requires_request_first():
    sim = Simulator(total=2)
    pod = pod_for(sim, 0)
    result = sim.finish_exit(pod.id)
    assert result.ok is False
    assert pod.state == "running"


def test_delivery_name_is_sanitised_and_bounded():
    sim = Simulator(total=1)
    pod = pod_for(sim, 0)
    sim.deliver(pod.id, "a" * 500)
    assert len(sim.artifacts[0]["name"]) == 80
    assert sim.deliver(pod_for(sim, 0).id, "x").ok is False  # already completed


def test_shrink_while_tile_is_mid_render_keeps_in_scope_work():
    sim = Simulator(total=6)
    sim.deliver(pod_for(sim, 0).id)
    sim.request_exit(pod_for(sim, 0).id)
    sim.finish_exit(pod_for(sim, 0).id)
    # tiles 1 and 2 now run; neither has delivered yet
    in_scope_pod = pod_for(sim, 1)
    mid_render_pod = pod_for(sim, 2)

    sim.set_total(2)  # scope becomes 0-1
    assert in_scope_pod.state == "running", "in-scope rendering continues untouched"
    assert mid_render_pod.state == "terminating", "out-of-scope rendering is asked to exit"
    assert sim.revoked == [], "nothing was delivered for tile 2, so nothing to withdraw"
    assert len(live(sim)) == 2, "both pods still occupy slots during termination"

    sim.set_total(6)
    assert tile(sim, 2).epoch == 2
    assert mid_render_pod.state == "terminating"
    assert [p.epoch for p in sim.pods if p.index == 2] == [1], "no replacement yet"

    sim.finish_exit(mid_render_pod.id)
    replacement = pod_for(sim, 2)
    assert replacement.epoch == 2 and replacement.id != mid_render_pod.id

    # in-scope pod 1 delivers normally
    assert sim.deliver(in_scope_pod.id).ok is True
    assert [a["index"] for a in sim.artifacts] == [0, 1]


def test_pending_in_scope_tile_is_not_redelivered_after_shrink():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    sim.deliver(pod_for(sim, 1).id)
    sim.request_exit(pod_for(sim, 0).id)
    sim.finish_exit(pod_for(sim, 0).id)  # tile 2 dispatched
    before = {t.index: t.attempts for t in sim.tiles}

    sim.set_total(2)  # tile 2 out of scope, still terminating
    after = {t.index: t.attempts for t in sim.tiles}
    assert after[0] == before[0] and after[1] == before[1]
    assert tile(sim, 0).completed and tile(sim, 1).completed


def test_slot_invariant_never_exceeded_under_concurrent_churn():
    import random
    import threading

    sim = Simulator(total=12)

    def churn(seed):
        rng = random.Random(seed)
        for _ in range(150):
            sim.set_total(rng.randint(1, 12))
            live = [p for p in sim.pods if p.state in ("running", "terminating")]
            assert len(live) <= MAX_SLOTS
            if live:
                pod = rng.choice(live)
                if pod.state == "running":
                    sim.deliver(pod.id)
                    sim.request_exit(pod.id)
                else:
                    sim.finish_exit(pod.id)

    threads = [threading.Thread(target=churn, args=(seed,)) for seed in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    snapshot = sim.snapshot()
    assert snapshot["stats"]["occupied"] <= MAX_SLOTS
    indices = [a["index"] for a in snapshot["artifacts"]]
    assert len(indices) == len(set(indices)), "no tile may appear twice in the artifact list"
