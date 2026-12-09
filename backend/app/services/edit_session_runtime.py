from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import queue
import threading
import time
from typing import Any

from backend.app.schemas.edit_session import (
    RenderJobPhase,
    RenderJobProgressMode,
    RenderJobResponse,
    RenderJobStages,
)


_STATUS_TO_PHASE: dict[str, RenderJobPhase] = {
    "queued": "queued",
    "preparing": "preparing_reference",
    "rendering": "rendering",
    "composing": "composing_audio",
    "committing": "committing",
    "completed": "completed",
    "paused": "paused",
    "cancelled_partial": "cancelled",
    "failed": "failed",
}
_INDETERMINATE_PHASES = {"queued", "loading_model", "preparing_reference", "rendering"}


def _infer_phase_and_mode(
    *,
    status: str,
    explicit_phase: RenderJobPhase | None = None,
    explicit_mode: RenderJobProgressMode | None = None,
    current_phase: RenderJobPhase | None = None,
) -> tuple[RenderJobPhase, RenderJobProgressMode]:
    phase = explicit_phase or _STATUS_TO_PHASE.get(status, current_phase or "queued")
    if explicit_mode is not None:
        return phase, explicit_mode
    mode: RenderJobProgressMode = "indeterminate" if phase in _INDETERMINATE_PHASES else "determinate"
    return phase, mode


class EditSessionRuntime:
    ACTIVE_STATUSES = {
        "preparing",
        "rendering",
        "composing",
        "committing",
        "pause_requested",
        "cancel_requested",
    }
    TERMINAL_STATUSES = {"paused", "cancelled_partial", "completed", "failed"}

    def __init__(self) -> None:
        self.lifecycle_lock = threading.RLock()
        self._lock = threading.RLock()
        self._jobs: dict[str, RenderJobResponse] = {}
        self._active_job_id: str | None = None
        self._subscribers: dict[str, set[queue.Queue[dict[str, Any]]]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}

    def start_job(self, job: RenderJobResponse) -> None:
        with self._lock:
            self.assert_can_start()
            started_job = job.model_copy(deep=True)
            if started_job.status == "queued":
                started_job.status = "preparing"
            phase, mode = _infer_phase_and_mode(
                status=started_job.status,
                explicit_phase=started_job.phase if started_job.phase != "queued" else None,
            )
            started_job.phase = phase
            started_job.progress_mode = mode
            started_job.progress_seq = max(1, started_job.progress_seq)
            started_job.updated_at = datetime.now(timezone.utc)
            self._jobs[started_job.job_id] = started_job
            self._active_job_id = started_job.job_id
            self._events[started_job.job_id] = []
            self._append_job_state_event_locked(started_job.job_id)

    def update_job(self, job_id: str, **changes: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            explicit_phase = changes.get("phase")
            explicit_mode = changes.get("progress_mode")
            status_changed = "status" in changes and changes["status"] != job.status
            for field_name, value in changes.items():
                if not hasattr(job, field_name):
                    continue
                if field_name == "progress" and value is not None:
                    value = max(0.0, min(1.0, float(value)))
                    # 同一作业内进度只能前进，防止迟到回调把进度拉回去。
                    if job.status not in self.TERMINAL_STATUSES:
                        value = max(job.progress, value)
                elif field_name == "stages" and isinstance(value, dict):
                    value = RenderJobStages.model_validate(value)
                setattr(job, field_name, value)
            if explicit_phase is not None or explicit_mode is not None or status_changed:
                phase, mode = _infer_phase_and_mode(
                    status=job.status,
                    explicit_phase=explicit_phase,
                    explicit_mode=explicit_mode,
                    current_phase=job.phase,
                )
                job.phase = phase
                job.progress_mode = mode
            job.progress_seq += 1
            job.updated_at = datetime.now(timezone.utc)
            if job.status not in self.ACTIVE_STATUSES and self._active_job_id == job_id:
                self._active_job_id = None
            self._append_job_state_event_locked(job_id)

    def update_stage(self, job_id: str, stage: str, **changes: Any) -> None:
        """Merge one stage without dropping sibling stage fields."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            stage_data = job.stages.model_dump()
            if stage not in stage_data:
                return
            stage_data[stage].update(changes)
            self.update_job(job_id, stages=RenderJobStages.model_validate(stage_data))

    def reset_stage(self, job_id: str, stage: str, **changes: Any) -> None:
        self.update_stage(job_id, stage, **{
            "state": "pending",
            "completed": 0,
            "total": 0,
            "progress": 0.0,
            "current_id": None,
            "current_checkpoint": None,
            "message": "",
            **changes,
        })

    def request_pause(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in self.ACTIVE_STATUSES:
                return False
            job.pause_requested = True
            job.status = "pause_requested"
            job.progress_seq += 1
            job.updated_at = datetime.now(timezone.utc)
            self._append_job_state_event_locked(job_id)
            return True

    def request_cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in self.ACTIVE_STATUSES:
                return False
            job.cancel_requested = True
            job.status = "cancel_requested"
            job.progress_seq += 1
            job.updated_at = datetime.now(timezone.utc)
            self._append_job_state_event_locked(job_id)
            return True

    def emit_event(self, job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            if job_id not in self._jobs:
                return
            self._append_event_locked(job_id, event_type, payload)

    def assert_can_start(self) -> None:
        if self._active_job_id is None:
            return
        active_job = self._jobs.get(self._active_job_id)
        if active_job is None or active_job.status not in self.ACTIVE_STATUSES:
            return
        raise RuntimeError("An active render job is already running.")

    def has_active_job(self) -> bool:
        with self._lock:
            if self._active_job_id is None:
                return False
            active_job = self._jobs.get(self._active_job_id)
            return active_job is not None and active_job.status in self.ACTIVE_STATUSES

    def subscribe(self, job_id: str, *, replay_history: bool = True) -> queue.Queue[dict[str, Any]]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=64)
        with self._lock:
            self._register_subscriber_locked(job_id, subscriber, replay_history=replay_history)
        return subscriber

    def subscribe_with_snapshot(
        self,
        job_id: str,
    ) -> tuple[RenderJobResponse | None, queue.Queue[dict[str, Any]]]:
        """在同一把锁内原子捕获作业快照并注册订阅者，避免状态检查与订阅之间漏掉终态事件。"""
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=64)
        with self._lock:
            job = self._jobs.get(job_id)
            snapshot = job.model_copy(deep=True) if job is not None else None
            is_live_job = snapshot is not None and snapshot.status not in self.TERMINAL_STATUSES
            self._register_subscriber_locked(job_id, subscriber, replay_history=not is_live_job)
        return snapshot, subscriber

    def _register_subscriber_locked(
        self,
        job_id: str,
        subscriber: queue.Queue[dict[str, Any]],
        *,
        replay_history: bool,
    ) -> None:
        subscribers = self._subscribers.setdefault(job_id, set())
        subscribers.add(subscriber)
        for event in self._events.get(job_id, []):
            # 活动作业重连/晚连接时需补发 segments_initialized，同时继续抑制历史阶段与段完成事件。
            if replay_history or event.get("event") == "segments_initialized":
                self._put_nowait(subscriber, event)

    def unsubscribe(self, job_id: str, subscriber: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subscribers = self._subscribers.get(job_id)
            if subscribers is None:
                return
            subscribers.discard(subscriber)
            if not subscribers:
                self._subscribers.pop(job_id, None)

    def get_job(self, job_id: str) -> RenderJobResponse | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return job.model_copy(deep=True)

    def wait_for_job_terminal(
        self,
        job_id: str,
        *,
        timeout_seconds: float = 10.0,
        poll_interval_seconds: float = 0.05,
    ) -> RenderJobResponse | None:
        deadline = time.monotonic() + timeout_seconds
        while True:
            snapshot = self.get_job(job_id)
            if snapshot is None or snapshot.status in self.TERMINAL_STATUSES:
                return snapshot
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for render job '{job_id}' to reach a terminal state.")
            time.sleep(poll_interval_seconds)

    def reset(self) -> None:
        with self._lock:
            self._jobs.clear()
            self._events.clear()
            self._subscribers.clear()
            self._active_job_id = None

    def _append_job_state_event_locked(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        self._append_event_locked(job_id, "job_state_changed", job.model_dump(mode="json"))

    def _append_event_locked(self, job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "event": event_type,
            "data": payload,
        }
        history = self._events.setdefault(job_id, [])
        history.append(event)
        if len(history) > 256:
            del history[:-256]
        stale: list[queue.Queue[dict[str, Any]]] = []
        for subscriber in self._subscribers.get(job_id, set()):
            try:
                self._put_nowait(subscriber, event)
            except Exception:
                stale.append(subscriber)
        for subscriber in stale:
            subscribers = self._subscribers.get(job_id)
            if subscribers is not None:
                subscribers.discard(subscriber)

    @staticmethod
    def _put_nowait(subscriber: queue.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
        if subscriber.full():
            with suppress(queue.Empty):
                subscriber.get_nowait()
        subscriber.put_nowait(payload)
