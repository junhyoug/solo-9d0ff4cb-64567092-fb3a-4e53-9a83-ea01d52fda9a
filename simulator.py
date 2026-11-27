"""State machine for the local Kubernetes Indexed Job tile-delivery drill.

The drill models a batch of map tiles numbered consecutively from 0.  At most
``MAX_SLOTS`` pods may occupy a delivery slot at once; a pod that is still
terminating keeps occupying its slot.  Shrinking the batch retires every tile
outside the new range, withdraws their delivered artifacts and asks their pods
to exit.  Expanding the batch re-opens those tiles: they must run again, and a
replacement pod for an index may only be dispatched after the previous pod of
the same index has completely exited.

Everything is kept in memory and guarded by a re-entrant lock.  The module is
deliberately independent of Flask so the state machine can be tested directly.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

MAX_SLOTS = 2
MAX_TOTAL = 100
DEFAULT_TOTAL = 6
MAX_EVENTS = 300
MAX_ARTIFACT_NAME = 80

LIVE_STATES = frozenset({"running", "terminating"})

TASK_STATE_LABELS = {
    "pending": "待派发",
    "running": "运行中",
    "waiting_pod_exit": "等待 Pod 退出",
    "completed": "已完成",
    "out_of_scope": "越界",
}

POD_STATE_LABELS = {
    "running": "运行中",
    "terminating": "退出中",
    "exited": "已退出",
}

EVENT_LEVELS = frozenset({"info", "success", "warning"})


class SimulatorError(ValueError):
    """Base class for simulator errors that map to HTTP error responses."""


class ValidationError(SimulatorError):
    """The command payload is invalid (maps to HTTP 400)."""


class NotFoundError(SimulatorError):
    """The referenced pod does not exist (maps to HTTP 404)."""


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str
    kind: str = "success"  # success | info | warning


@dataclass
class Tile:
    index: int
    epoch: int = 1
    in_scope: bool = True
    completed: bool = False
    attempts: int = 0
    artifact: dict[str, Any] | None = None


@dataclass
class Pod:
    id: str
    index: int
    epoch: int
    attempt: int
    state: str = "running"
    created_at: str = ""
    exit_requested_at: str | None = None
    exited_at: str | None = None
    delivery_name: str | None = None
    delivery_at: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _compress(numbers: list[int]) -> list[str]:
    """Compress sorted integers into human readable ranges, e.g. 3-5, 8."""
    if not numbers:
        return []
    parts: list[str] = []
    start = prev = numbers[0]
    for value in numbers[1:]:
        if value == prev + 1:
            prev = value
            continue
        parts.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = value
    parts.append(str(start) if start == prev else f"{start}-{prev}")
    return parts


class Simulator:
    """In-memory Indexed Job drill state with automatic slot filling."""

    def __init__(self, total: int = DEFAULT_TOTAL) -> None:
        total = self._valid_total(total)
        self.lock = threading.RLock()
        self.events: list[dict[str, Any]] = []
        self._seq = 0
        self.total = 0
        self.tiles: list[Tile] = []
        self.pods: list[Pod] = []
        self.artifacts: list[dict[str, Any]] = []
        self.revoked: list[dict[str, Any]] = []

        with self.lock:
            self._rebuild(total)
            self._log(
                "info",
                f"演练开始：切片 0-{total - 1} 共 {total} 片，"
                f"同时最多占用 {MAX_SLOTS} 个名额。",
            )
            self._dispatch()

    # ------------------------------------------------------------------ reset

    def reset(self, total: int | None = None) -> ActionResult:
        with self.lock:
            total = DEFAULT_TOTAL if total is None else self._valid_total(total)
            self._rebuild(total)
            self.events.clear()
            self._seq = 0
            self._log(
                "info",
                f"演练重置：切片 0-{total - 1} 共 {total} 片，"
                f"同时最多占用 {MAX_SLOTS} 个名额。",
            )
            dispatched = self._dispatch()
            message = f"演练已重置，切片总数 {total}。"
            if dispatched:
                message += f" 已派发 {', '.join(pod.id for pod in dispatched)}。"
            return ActionResult(True, message, "success")

    def _rebuild(self, total: int) -> None:
        self.total = total
        self.tiles = [Tile(index=i) for i in range(total)]
        self.pods = []
        self.artifacts = []
        self.revoked = []

    # ------------------------------------------------------------------ total

    def set_total(self, total: int) -> ActionResult:
        total = self._valid_total(total)
        with self.lock:
            old = self.total
            if total == old:
                return ActionResult(True, f"切片总数已经是 {total}，没有变化。", "info")

            if total < old:
                affected, withdrawn, terminating = self._shrink(old, total)
                self.total = total
                message = f"范围缩减：切片总数 {old} → {total}。"
                details: list[str] = []
                if affected:
                    details.append(f"切片 {', '.join(_compress(affected))} 越界")
                if withdrawn:
                    details.append(f"撤下 {withdrawn} 份越界成果")
                if terminating:
                    details.append(f"{terminating} 个越界 Pod 开始退出（仍占名额）")
                if details:
                    message += " " + "；".join(details) + "。"
                message += " 范围内的任务与成果保持不变。"
            else:
                restored, fresh, blocked = self._expand(old, total)
                self.total = total
                message = f"范围扩回：切片总数 {old} → {total}。"
                details = []
                if restored:
                    details.append(f"{restored} 片重新排队（轮次 +1）")
                if fresh:
                    details.append(f"{fresh} 片首次纳入")
                if blocked:
                    details.append(f"{blocked} 片需等待同号旧 Pod 退出")
                if details:
                    message += " " + "；".join(details) + "。"
                message += " 已按空余名额继续派发。"

            dispatched = self._dispatch()
            if dispatched:
                message += f" 新派发 {', '.join(pod.id for pod in dispatched)}。"
            return ActionResult(True, message, "success")

    def _shrink(self, old: int, new: int) -> tuple[list[int], int, int]:
        affected: list[int] = []
        withdrawn = 0
        terminating = 0
        for index in range(new, old):
            tile = self.tiles[index]
            if not tile.in_scope:
                continue
            tile.in_scope = False
            affected.append(index)

            if tile.completed and tile.artifact is not None:
                record = tile.artifact
                tile.completed = False
                tile.artifact = None
                self.artifacts = [item for item in self.artifacts if item["index"] != index]
                revoked = dict(record)
                revoked["revoked_at"] = _now()
                revoked["reason"] = "切片越界，成果撤下"
                self.revoked.append(revoked)
                withdrawn += 1
                self._log(
                    "warning",
                    f"撤下切片 {index} 的成果 {record['name']}（越界）。",
                )

            for pod in self.pods:
                if pod.index == index and pod.state == "running":
                    pod.state = "terminating"
                    pod.exit_requested_at = _now()
                    terminating += 1
                    self._log(
                        "warning",
                        f"越界切片 {index} 的 Pod {pod.id} 开始退出，"
                        "退出完成前仍占用名额。",
                    )

        if affected:
            self._log(
                "info",
                f"范围缩减：切片总数 {old} → {new}，"
                f"切片 {', '.join(_compress(affected))} 越界。",
            )
        return affected, withdrawn, terminating

    def _expand(self, old: int, new: int) -> tuple[int, int, int]:
        restored = 0
        fresh = 0
        blocked = 0
        for index in range(old, new):
            if index < len(self.tiles):
                tile = self.tiles[index]
                if tile.in_scope:  # defensive: should not happen
                    continue
                tile.in_scope = True
                tile.epoch += 1
                tile.completed = False
                tile.artifact = None
                restored += 1
                if any(p.index == index and p.state in LIVE_STATES for p in self.pods):
                    blocked += 1
                    self._log(
                        "warning",
                        f"切片 {index} 回到范围并进入第 {tile.epoch} 轮，"
                        "需等待同号旧 Pod 退出后才能补派。",
                    )
            else:
                self.tiles.append(Tile(index=index))
                fresh += 1

        if restored or fresh:
            self._log(
                "info",
                f"范围扩回：切片总数 {old} → {new}，"
                f"重新排队 {restored} 片，首次纳入 {fresh} 片。",
            )
        return restored, fresh, blocked

    # ------------------------------------------------------------------- pods

    def deliver(self, pod_id: str, name: str | None = None) -> ActionResult:
        with self.lock:
            pod = self._get_pod(pod_id)
            tile = self.tiles[pod.index]

            if pod.state == "exited":
                return self._reject(f"Pod {pod.id} 已退出，不能再交件。")
            if pod.epoch != tile.epoch:
                return self._reject(
                    f"旧 Pod {pod.id} 属于第 {pod.epoch} 轮，"
                    f"切片 {tile.index} 当前是第 {tile.epoch} 轮，成果不入清单。"
                )
            if not tile.in_scope:
                return self._reject(f"切片 {tile.index} 已越界，成果不入清单。")
            if pod.state == "terminating":
                return self._reject(f"Pod {pod.id} 正在退出，成果不入清单。")
            if tile.completed:
                return self._reject(f"切片 {tile.index} 已有有效成果，重复交件不入清单。")

            now = _now()
            artifact_name = self._artifact_name(name, tile, pod)
            digest = hashlib.sha256(
                f"{pod.id}|{tile.index}|{tile.epoch}|{artifact_name}|{now}".encode()
            ).hexdigest()[:12]
            record = {
                "index": tile.index,
                "pod_id": pod.id,
                "epoch": tile.epoch,
                "attempt": pod.attempt,
                "name": artifact_name,
                "digest": digest,
                "delivered_at": now,
            }
            tile.completed = True
            tile.artifact = record
            self.artifacts.append(record)
            pod.delivery_name = artifact_name
            pod.delivery_at = now
            self._log(
                "success",
                f"切片 {tile.index} 收下成果 {artifact_name}（{pod.id}）。",
            )
            return ActionResult(
                True,
                f"切片 {tile.index} 已收下成果 {artifact_name}；Pod 仍占名额，退出后释放。",
            )

    def request_exit(self, pod_id: str) -> ActionResult:
        with self.lock:
            pod = self._get_pod(pod_id)
            if pod.state == "exited":
                return ActionResult(False, f"Pod {pod.id} 已经退出。", "warning")
            if pod.state == "terminating":
                return ActionResult(
                    False, f"Pod {pod.id} 已经在退出中，仍占用名额。", "warning"
                )
            pod.state = "terminating"
            pod.exit_requested_at = _now()
            self._log(
                "info",
                f"Pod {pod.id} 开始退出：名额仍被占用，完成退出后才释放。",
            )
            return ActionResult(
                True, f"Pod {pod.id} 开始退出；退出完成前仍占用 1 个名额。"
            )

    def finish_exit(self, pod_id: str) -> ActionResult:
        with self.lock:
            pod = self._get_pod(pod_id)
            if pod.state == "exited":
                return ActionResult(False, f"Pod {pod.id} 已经退出。", "warning")
            if pod.state == "running":
                return ActionResult(
                    False, f"Pod {pod.id} 还在运行，请先请求退出。", "warning"
                )
            pod.state = "exited"
            pod.exited_at = _now()
            tile = self.tiles[pod.index]
            if not tile.completed and tile.in_scope:
                self._log(
                    "info",
                    f"Pod {pod.id} 已退出，切片 {tile.index} 尚未交件，重新排队。",
                )
            elif not tile.completed:
                self._log(
                    "info",
                    f"Pod {pod.id} 已退出；切片 {tile.index} 仍在范围外，不参与派发。",
                )
            else:
                self._log("info", f"Pod {pod.id} 已退出，名额释放。")

            dispatched = self._dispatch()
            message = f"Pod {pod.id} 已退出，释放 1 个名额。"
            if dispatched:
                message += f" 已补派 {', '.join(item.id for item in dispatched)}。"
            return ActionResult(True, message)

    # --------------------------------------------------------------- internals

    def _dispatch(self) -> list[Pod]:
        """Fill free slots with the lowest eligible in-scope tiles.

        A slot is held by every pod in a live state, including pods that are
        still terminating.  At most one live pod may exist per tile index, so a
        replacement for an index is only created after the old pod has exited.
        """
        created: list[Pod] = []
        live_pods = [pod for pod in self.pods if pod.state in LIVE_STATES]
        live_indices = {pod.index for pod in live_pods}
        occupied = len(live_pods)
        for tile in self.tiles[: self.total]:
            if occupied >= MAX_SLOTS:
                break
            if not tile.in_scope or tile.completed:
                continue
            if tile.index in live_indices:
                continue

            tile.attempts += 1
            pod = Pod(
                id=f"tile-{tile.index:04d}-e{tile.epoch}-a{tile.attempts}",
                index=tile.index,
                epoch=tile.epoch,
                attempt=tile.attempts,
                state="running",
                created_at=_now(),
            )
            self.pods.append(pod)
            live_indices.add(tile.index)
            occupied += 1
            created.append(pod)
            self._log(
                "info",
                f"派发 {pod.id}：切片 {tile.index}，第 {tile.epoch} 轮，"
                f"第 {tile.attempts} 次尝试。",
            )
        return created

    def _get_pod(self, pod_id: str) -> Pod:
        for pod in self.pods:
            if pod.id == pod_id:
                return pod
        raise NotFoundError(f"找不到 Pod {pod_id}。")

    def _artifact_name(self, raw: str | None, tile: Tile, pod: Pod) -> str:
        default = f"tile-{tile.index:04d}-e{tile.epoch}-a{pod.attempt}.png"
        if raw is None:
            return default
        name = "".join(ch for ch in str(raw).strip() if ch.isprintable())
        if not name:
            return default
        return name[:MAX_ARTIFACT_NAME]

    def _reject(self, message: str) -> ActionResult:
        self._log("warning", f"拒收：{message}")
        return ActionResult(False, message, "warning")

    def _log(self, level: str, message: str) -> None:
        self._seq += 1
        self.events.append(
            {"seq": self._seq, "at": _now(), "level": level, "message": message}
        )
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]

    @staticmethod
    def _valid_total(total: int) -> int:
        if isinstance(total, bool) or not isinstance(total, int):
            raise ValidationError("切片总数必须是整数。")
        if total < 0 or total > MAX_TOTAL:
            raise ValidationError(f"切片总数必须在 0 到 {MAX_TOTAL} 之间。")
        return total

    # ---------------------------------------------------------------- snapshot

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            live = [pod for pod in self.pods if pod.state in LIVE_STATES]
            live_by_index = {pod.index: pod for pod in live}
            tiles = [
                self._tile_view(tile, live_by_index)
                for tile in self.tiles[: self.total]
            ]
            out_of_scope = [
                self._tile_view(tile, live_by_index)
                for tile in self.tiles[self.total :]
                if tile.index in live_by_index or tile.attempts > 0
            ]
            pods = [self._pod_view(pod) for pod in reversed(self.pods)]
            in_scope_tiles = self.tiles[: self.total]
            completed = sum(1 for tile in in_scope_tiles if tile.completed)
            pending = sum(
                1
                for tile in in_scope_tiles
                if not tile.completed and tile.index not in live_by_index
            )
            running = sum(1 for pod in self.pods if pod.state == "running")
            terminating = sum(1 for pod in self.pods if pod.state == "terminating")
            occupied = len(live)
            return {
                "total": self.total,
                "max_slots": MAX_SLOTS,
                "max_total": MAX_TOTAL,
                "scope": {"from": 0, "to": self.total - 1} if self.total else None,
                "tiles": tiles,
                "out_of_scope_tiles": out_of_scope,
                "pods": pods,
                "artifacts": [dict(item) for item in self.artifacts],
                "revoked": [dict(item) for item in reversed(self.revoked)],
                "events": [dict(item) for item in reversed(self.events)],
                "stats": {
                    "occupied": occupied,
                    "free": MAX_SLOTS - occupied,
                    "completed": completed,
                    "pending": pending,
                    "running_pods": running,
                    "terminating_pods": terminating,
                    "accepted": len(self.artifacts),
                    "revoked": len(self.revoked),
                    "created_tiles": len(self.tiles),
                },
            }

    def _tile_view(
        self, tile: Tile, live_by_index: dict[int, Pod]
    ) -> dict[str, Any]:
        pod = live_by_index.get(tile.index)
        if not tile.in_scope:
            state = "out_of_scope"
        elif tile.completed:
            state = "completed"
        elif pod is not None and pod.state == "terminating":
            state = "waiting_pod_exit"
        elif pod is not None:
            state = "running"
        else:
            state = "pending"
        return {
            "index": tile.index,
            "epoch": tile.epoch,
            "attempts": tile.attempts,
            "in_scope": tile.in_scope,
            "completed": tile.completed,
            "state": state,
            "state_label": TASK_STATE_LABELS[state],
            "pod_id": pod.id if pod else None,
            "pod_state": pod.state if pod else None,
            "pod_state_label": POD_STATE_LABELS[pod.state] if pod else None,
            "artifact": dict(tile.artifact) if tile.artifact else None,
        }

    def _pod_view(self, pod: Pod) -> dict[str, Any]:
        tile = self.tiles[pod.index] if pod.index < len(self.tiles) else None
        return {
            "id": pod.id,
            "index": pod.index,
            "epoch": pod.epoch,
            "attempt": pod.attempt,
            "state": pod.state,
            "state_label": POD_STATE_LABELS[pod.state],
            "created_at": pod.created_at,
            "exit_requested_at": pod.exit_requested_at,
            "exited_at": pod.exited_at,
            "delivery_name": pod.delivery_name,
            "delivery_at": pod.delivery_at,
            "holds_slot": pod.state in LIVE_STATES,
            "tile_epoch": tile.epoch if tile else None,
            "tile_in_scope": tile.in_scope if tile else False,
            "stale": bool(tile and pod.epoch != tile.epoch),
        }
