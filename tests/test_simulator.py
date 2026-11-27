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


def latest_pod(state: Simulator, index: int):
    matches = [p for p in state.pods if p.index == index]
    assert matches, index
    return matches[-1]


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



# --------------------------------------------------------------- failure rules


def test_failure_counts_at_once_and_slot_held_until_exit():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    result = sim.report_failure(pod0.id)
    assert result.ok is True
    assert tile(sim, 0).failures == 1
    assert pod0.state == "terminating", "failed pod starts exiting at once"
    assert len(live(sim)) == MAX_SLOTS, "terminating pod still holds its slot"
    assert pod0.exit_reason == "failure"
    assert sim.snapshot()["stats"]["occupied"] == 2

    sim.finish_exit(pod0.id)
    replacement = pod_for(sim, 0)
    assert replacement.epoch == 1 and replacement.attempt == 2, "same round re-dispatch"


def test_failed_pod_cannot_deliver_and_ordinary_exit_is_not_failure():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    sim.report_failure(pod0.id)
    late = sim.deliver(pod0.id)
    assert late.ok is False and "退出" in late.message
    assert sim.artifacts == []

    pod1 = pod_for(sim, 1)
    sim.request_exit(pod1.id)
    sim.finish_exit(pod1.id)
    assert tile(sim, 0).failures == 1 and tile(sim, 1).failures == 0
    assert sim.snapshot()["stats"]["failures"] == 1


def test_same_pod_reporting_again_does_not_double_count():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    assert sim.report_failure(pod0.id).ok is True
    again = sim.report_failure(pod0.id)
    assert again.ok is False and "不重复计数" in again.message
    assert tile(sim, 0).failures == 1
    assert sim.snapshot()["stats"]["failures"] == 1


def test_failure_rejected_for_delivered_or_terminating_pod():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    sim.deliver(pod0.id)
    assert sim.report_failure(pod0.id).ok is False
    assert tile(sim, 0).failures == 0

    pod1 = pod_for(sim, 1)
    sim.request_exit(pod1.id)
    assert sim.report_failure(pod1.id).ok is False
    assert tile(sim, 1).failures == 0


def test_two_failures_stop_one_tile_others_keep_dispatching():
    sim = Simulator(total=6)
    pod1 = pod_for(sim, 1)
    sim.report_failure(pod1.id)          # tile 1, failure 1
    sim.finish_exit(pod1.id)             # tile 1 attempt 2 dispatched
    second = pod_for(sim, 1)
    assert second.attempt == 2

    result = sim.report_failure(second.id)   # tile 1, failure 2 -> stopped
    assert result.ok is True and "停止派发" in result.message
    assert tile(sim, 1).stopped is True
    assert sim.batch_state == "running", "one stopped tile does not stop the batch"

    sim.finish_exit(second.id)
    # tile 1 is stopped, so the lowest waiting tile (2) is dispatched instead
    assert pod_for(sim, 2) is not None
    assert latest_pod(sim, 1).state == "exited"
    snap = sim.snapshot()
    assert snap["tiles"][1]["state"] == "stopped"
    assert snap["stats"]["stopped_tiles"] == 1
    assert snap["stats"]["failed_tiles"] == 1


def test_reopened_tile_starts_failure_count_from_zero():
    sim = Simulator(total=4)
    pod0 = pod_for(sim, 0)
    sim.report_failure(pod0.id)
    sim.finish_exit(pod0.id)
    sim.report_failure(pod_for(sim, 0).id)   # tile 0 stopped with 2 failures
    assert tile(sim, 0).stopped

    sim.set_total(0)
    sim.set_total(4)                          # tile 0 re-opened at epoch 2
    assert tile(sim, 0).epoch == 2
    assert tile(sim, 0).failures == 0
    assert tile(sim, 0).stopped is False
    assert tile(sim, 0).failed_pod_ids == set()


def test_two_stopped_tiles_stop_batch_and_preserve_delivered_artifacts():
    sim = Simulator(total=8)
    pod0 = pod_for(sim, 0)
    sim.deliver(pod0.id)                      # this artifact must survive

    # stop tile 1 after two failures
    sim.report_failure(pod_for(sim, 1).id)
    sim.finish_exit(latest_pod(sim, 1).id)
    sim.report_failure(pod_for(sim, 1).id)
    assert tile(sim, 1).stopped
    sim.finish_exit(latest_pod(sim, 1).id)

    # make tile 2 fail once, then free its slot so tile 3 runs
    sim.report_failure(pod_for(sim, 2).id)
    sim.finish_exit(latest_pod(sim, 2).id)
    assert pod_for(sim, 2) is not None        # tile 2 retried
    assert tile(sim, 2).failures == 1

    # second failure on tile 2 -> two stopped tiles -> batch stop
    result = sim.report_failure(pod_for(sim, 2).id)
    assert result.ok is True and "整批停止派发" in result.message
    assert tile(sim, 2).stopped
    assert sim.batch_state == "winding_down"
    assert sim.batch_stop_indices == [1, 2]
    assert all(p.state in ("terminating", "exited") for p in sim.pods)
    assert [a["index"] for a in sim.artifacts] == [0], "delivered artifact kept"
    assert sim.snapshot()["batch"]["state"] == "winding_down"

    # after batch stop only finish-exit and reset are allowed
    running = [p for p in sim.pods if p.state == "terminating"]
    assert sim.request_exit(running[0].id).ok is False
    assert sim.deliver(pod0.id).ok is False
    assert sim.set_total(3).ok is False
    assert sim.report_failure(running[0].id).ok is False

    # the batch only turns failed after the last pod has exited
    for pod in running[:-1]:
        sim.finish_exit(pod.id)
    assert sim.batch_state == "winding_down", "still winding down while one pod lives"
    last = sim.finish_exit(running[-1].id)
    assert last.ok is True and "整批从收尾转为失败" in last.message
    assert sim.batch_state == "failed"
    snap = sim.snapshot()
    assert snap["batch"]["state"] == "failed"
    assert snap["batch"]["state_label"].startswith("失败")
    assert [a["index"] for a in snap["artifacts"]] == [0]
    assert snap["stats"]["occupied"] == 0

    # results stay visible and reset still works
    assert snap["total"] == 8
    sim.reset(2)
    assert sim.batch_state == "running"
    assert sim.snapshot()["stats"]["accepted"] == 0


def test_batch_stop_counts_only_tiles_still_in_scope():
    sim = Simulator(total=6)
    # stop tile 1 with two failures
    sim.report_failure(pod_for(sim, 1).id)
    sim.finish_exit(latest_pod(sim, 1).id)
    sim.report_failure(pod_for(sim, 1).id)
    sim.finish_exit(latest_pod(sim, 1).id)
    assert tile(sim, 1).stopped

    sim.set_total(1)  # tile 1 leaves the scope, tile 0 stays
    assert tile(sim, 1).stopped and not tile(sim, 1).in_scope

    # tile 0 fails twice: only one *in-scope* stopped tile, so the batch goes on
    sim.report_failure(pod_for(sim, 0).id)
    sim.finish_exit(latest_pod(sim, 0).id)
    sim.report_failure(pod_for(sim, 0).id)
    assert tile(sim, 0).stopped
    assert sim.batch_state == "running", "out-of-scope stopped tiles do not count"
    assert sim.snapshot()["stats"]["stopped_tiles"] == 1


def test_two_failures_from_two_pods_on_same_tile_stop_it():
    sim = Simulator(total=4)
    sim.report_failure(pod_for(sim, 0).id)
    sim.finish_exit(latest_pod(sim, 0).id)
    assert tile(sim, 0).failures == 1 and not tile(sim, 0).stopped
    sim.report_failure(pod_for(sim, 0).id)  # a different pod, same round
    assert tile(sim, 0).failures == 2 and tile(sim, 0).stopped


def test_failure_state_is_per_round_after_expand():
    sim = Simulator(total=4)
    sim.report_failure(pod_for(sim, 0).id)
    sim.finish_exit(latest_pod(sim, 0).id)
    sim.report_failure(pod_for(sim, 0).id)   # tile 0 stopped in epoch 1
    sim.set_total(0)
    sim.finish_exit(latest_pod(sim, 0).id)    # old failed pod must exit first
    sim.set_total(4)                          # back at epoch 2
    assert tile(sim, 0).epoch == 2 and tile(sim, 0).failures == 0
    current = pod_for(sim, 0)
    assert current.epoch == 2, "a fresh pod runs the new round"
    sim.report_failure(current.id)
    assert tile(sim, 0).failures == 1, "new round counts from scratch"
    assert sim.batch_state == "running"


def test_failure_is_rejected_while_winding_down_or_failed():
    sim = Simulator(total=4)
    # stop tile 0 and tile 1 -> batch stop
    for index in (0, 1):
        for _ in range(2):
            sim.report_failure(pod_for(sim, index).id)
            sim.finish_exit(latest_pod(sim, index).id)
    assert sim.batch_state == "winding_down"
    pod = [p for p in sim.pods if p.state == "terminating"][0]
    assert sim.report_failure(pod.id).ok is False
    assert sim.snapshot()["stats"]["failures"] == 4


def test_slot_invariant_with_failures_under_concurrency():
    import random
    import threading

    sim = Simulator(total=10)

    def churn(seed):
        rng = random.Random(seed)
        for _ in range(120):
            live = [p for p in sim.pods if p.state in ("running", "terminating")]
            if live:
                pod = rng.choice(live)
                if pod.state == "terminating":
                    sim.finish_exit(pod.id)
                elif rng.random() < 0.5:
                    sim.report_failure(pod.id)
                else:
                    sim.request_exit(pod.id)
            assert len([p for p in sim.pods if p.state in ("running", "terminating")]) <= MAX_SLOTS
            if sim.batch_state != "running":
                break

    threads = [threading.Thread(target=churn, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    snap = sim.snapshot()
    assert snap["stats"]["occupied"] <= MAX_SLOTS
    for view in snap["tiles"]:
        assert view["failures"] <= 2 or view["stopped"]
