"""One job at a time (backup, verify, restore, or preview), run in a background thread."""
from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from ..core.errors import JobBusy
from ..core.manifest import now_iso
from .events import EventBus


@dataclass
class Job:
    kind: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: str = field(default_factory=now_iso)
    cancel: threading.Event = field(default_factory=threading.Event)
    status: str = "running"            # running, completed, cancelled, failed
    run_id: Optional[int] = None
    finished_at: Optional[str] = None
    result: Optional[dict] = None
    error: Optional[str] = None
    payload: Any = None                # whatever prepare() wants to hand to the worker
    thread: Optional[threading.Thread] = None

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "status": self.status, "run_id": self.run_id,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "cancel_requested": self.cancel.is_set(), "error": self.error, "result": self.result}


class JobManager:
    def __init__(self, bus: EventBus):
        self.bus = bus
        self._lock = threading.Lock()
        self.current: Optional[Job] = None
        self.last: Optional[Job] = None

    def _claim(self, kind: str) -> Job:
        with self._lock:
            if self.current is not None:
                raise JobBusy(f"A {self.current.kind} is already running")
            self.current = Job(kind=kind)
            return self.current

    def _release(self, job: Job, result: Optional[dict] = None, error: Optional[str] = None) -> None:
        with self._lock:
            job.result = result
            job.error = error
            job.status = (result or {}).get("status", "failed" if error else "completed")
            job.finished_at = now_iso()
            if self.current is job:
                self.current = None
            self.last = job

    def start(self, kind: str, work: Callable[[Job], dict],
              prepare: Optional[Callable[[Job], None]] = None) -> Job:
        """Claim the slot, run prepare(job) synchronously (errors propagate to the caller),
        then run work(job) in a daemon thread."""
        job = self._claim(kind)
        try:
            if prepare is not None:
                prepare(job)
        except BaseException as e:
            self._release(job, error=str(e))
            raise
        job.thread = threading.Thread(target=self._run, args=(job, work), name=f"sbm-{kind}", daemon=True)
        job.thread.start()
        return job

    def _run(self, job: Job, work: Callable[[Job], dict]) -> None:
        try:
            result = work(job)
        except Exception as e:
            self._release(job, error=str(e))
            self.bus.publish({"type": "error", "job": job.kind, "run_id": job.run_id, "message": str(e)})
            self.bus.publish({"type": "done", "job": job.kind, "run_id": job.run_id, "status": "failed",
                              "message": str(e)})
        else:
            self._release(job, result=result)

    @contextmanager
    def exclusive(self, kind: str) -> Iterator[Job]:
        """Hold the slot for a synchronous job such as preview."""
        job = self._claim(kind)
        try:
            yield job
        finally:
            self._release(job, result={"status": "completed"})

    def cancel_current(self, run_id: Optional[int] = None) -> Optional[Job]:
        with self._lock:
            job = self.current
            if job is None or (run_id is not None and job.run_id != run_id):
                return None
            job.cancel.set()
            return job

    def status(self) -> dict:
        with self._lock:
            return {"current": self.current.to_dict() if self.current else None,
                    "last": self.last.to_dict() if self.last else None}

    def wait(self, timeout: Optional[float] = None) -> None:
        """Block until the current job's thread ends (used by tests and shutdown)."""
        job = self.current
        if job is not None and job.thread is not None:
            job.thread.join(timeout)
