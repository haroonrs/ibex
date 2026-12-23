"""In-memory background jobs for V2 sourcing runs, so callers can poll progress
instead of holding one request open for the whole run.

Jobs live in this process only: with more than one backend instance behind a
load balancer, polls must reach the instance that started the job (one task,
or sticky sessions). Finished jobs are dropped after SOURCING_JOB_TTL_SECONDS.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, Callable, Optional
from uuid import uuid4

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import RunUsage

logger = logging.getLogger(__name__)


class TooManyJobs(RuntimeError):
    pass


@dataclass
class SourcingJob:
    job_id: str
    started: float = field(default_factory=time.monotonic)
    finished: Optional[float] = None
    status: str = "running"  # running | succeeded | cancelled | failed
    stage: str = "starting"  # starting | discovering | enriching | finishing | done
    progress: dict[str, Any] = field(default_factory=dict)
    leads: list[Any] = field(default_factory=list)
    usage: RunUsage = field(default_factory=RunUsage)
    result: Any = None
    error: Optional[str] = None
    # Set by POST /v2/sourcing-jobs/{id}/cancel; the run checks it and returns
    # the leads qualified so far.
    stop_requested: threading.Event = field(default_factory=threading.Event)

    def should_stop(self) -> bool:
        return self.stop_requested.is_set()

    def on_progress(self, event: dict[str, Any]) -> None:
        event = dict(event)
        if "leads" in event:
            self.leads = list(event.pop("leads"))
        self.stage = event.get("stage", self.stage)
        self.progress = {**self.progress, **event}

    def view(self) -> dict[str, Any]:
        end = self.finished or time.monotonic()
        body: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "elapsed_seconds": round(end - self.started, 1),
            "usage": self.usage.snapshot(),
            "error": self.error,
            "stop_requested": self.should_stop(),
        }
        if self.status in ("succeeded", "cancelled"):
            body["result"] = self.result.model_dump(mode="json")
        else:
            body["leads"] = [lead.model_dump(mode="json") for lead in self.leads]
        return body


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, SourcingJob] = {}
        self._lock = threading.Lock()

    def _purge(self) -> None:
        ttl = get_settings().SOURCING_JOB_TTL_SECONDS
        now = time.monotonic()
        for job_id in [j.job_id for j in self._jobs.values() if j.finished and now - j.finished > ttl]:
            del self._jobs[job_id]

    def start(self, run: Callable[[SourcingJob], Any]) -> SourcingJob:
        """Start ``run(job)`` in a background thread; its return value becomes
        the job's result."""
        with self._lock:
            self._purge()
            running = sum(job.status == "running" for job in self._jobs.values())
            if running >= get_settings().MAX_RUNNING_SOURCING_JOBS:
                raise TooManyJobs(f"{running} sourcing run(s) already in progress; try again when one finishes.")
            job = SourcingJob(job_id=str(uuid4()))
            self._jobs[job.job_id] = job

        def target() -> None:
            try:
                job.result = run(job)
                job.status = "cancelled" if job.should_stop() else "succeeded"
            except Exception as exc:
                logger.exception("sourcing_job_failed job_id=%s", job.job_id)
                job.error = str(exc) or exc.__class__.__name__
                job.status = "failed"
            finally:
                job.stage = "done"
                job.finished = time.monotonic()

        threading.Thread(target=target, name=f"sourcing-{job.job_id[:8]}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Optional[SourcingJob]:
        with self._lock:
            return self._jobs.get(job_id)


jobs = JobStore()
