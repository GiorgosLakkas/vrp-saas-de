"""Bounded, single-process async optimization jobs; no durable queue."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable
from uuid import uuid4

from fastapi import HTTPException

from app.services import job_idempotency as keys

logger = logging.getLogger(__name__)
TERMINAL = {"succeeded", "failed", "cancelled"}


def now():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Job:
    id: str
    created_at: str
    organization_id: str | None = None
    status: str = "queued"
    started_at: str | None = None
    finished_at: str | None = None
    result: dict | None = None
    error: dict | None = None
    task: asyncio.Task | None = None

    def snapshot(self):
        return {key: getattr(self, key) for key in (
            "id", "status", "created_at", "started_at", "finished_at", "result", "error"
        )}


class JobManager:
    """All state is confined to the application event loop.

    One active job by default, eight waiting jobs, 32 retained terminal
    snapshots. The existing isolated worker supervisor enforces CPU execution
    deadlines. Queue wait is separate from the solve budget.
    """

    def __init__(self, max_running=1, max_queued=8, max_finished=32, max_per_organization=None):
        if min(max_running, max_queued, max_finished) < 1:
            raise ValueError("Job limits must be positive")
        self.max_running = max_running
        self.max_queued = max_queued
        self.max_finished = max_finished
        if max_per_organization is not None and max_per_organization < 1:
            raise ValueError('Company job limit must be positive')
        self.max_per_organization = max_per_organization
        self.jobs: OrderedDict[str, Job] = OrderedDict()
        self.pending = OrderedDict()
        self.active = set()
        self.closed = False
        # Development-only, in-process idempotency records (Sprint 22A):
        # (scope, key) -> [request_hash, job_id or None, expires_monotonic].
        # Lost at restart; durable mode is required for restart semantics.
        self.requests: OrderedDict[tuple, list] = OrderedDict()
        self.request_lock = asyncio.Lock()
        self.max_requests = 1024

    async def submit_request(self, execute, persist, *, organization_id=None, request_key=None,
                             request_hash=None, charge=None):
        """Returns (snapshot, replayed). charge is an awaitable factory.

        Serialized by an event-loop lock so the lookup, charge and admission
        of one key never interleave. A rejected admission keeps the charged
        key so a retry with the same key is not charged again.
        """
        if request_key is None:
            if charge is not None:
                await charge()
            return self.submit(execute, persist, organization_id=organization_id).snapshot(), False
        async with self.request_lock:
            clock = time.monotonic()
            for name in [k for k, v in self.requests.items() if v[2] <= clock]:
                self.requests.pop(name)
            name = (keys.scope(organization_id), request_key)
            known = self.requests.get(name)
            if known is not None:
                if known[0] != request_hash:
                    raise HTTPException(409, keys.CONFLICT)
                if known[1] is not None:
                    job = self.jobs.get(known[1])
                    if job is None or job.organization_id != organization_id:
                        raise HTTPException(410, keys.EXPIRED)
                    return job.snapshot(), True
            else:
                if charge is not None:
                    await charge()
                known = [request_hash, None, clock + keys.RETENTION_SECONDS]
                self.requests[name] = known
                while len(self.requests) > self.max_requests:
                    self.requests.popitem(last=False)
            job = self.submit(execute, persist, organization_id=organization_id)
            known[1] = job.id
            return job.snapshot(), False

    def submit(self, execute: Callable[[], Awaitable[dict]],
               persist: Callable[[dict], Awaitable[None]], *, organization_id=None) -> Job:
        if self.closed or len(self.pending) >= self.max_queued:
            raise HTTPException(503, "Optimization job queue is full or unavailable",
                                headers={"Retry-After": "1"})
        if self.max_per_organization is not None:
            outstanding = sum(j.organization_id == organization_id and j.status not in TERMINAL for j in self.jobs.values())
            if outstanding >= self.max_per_organization:
                raise HTTPException(429, 'Company outstanding job limit reached', headers={'Retry-After': '5'})
        job = Job(uuid4().hex, now(), organization_id=organization_id)
        self.jobs[job.id] = job
        self.pending[job.id] = (execute, persist)
        self._dispatch()
        return job

    def get(self, job_id, organization_id=None):
        job = self.jobs.get(job_id)
        if job is None or job.organization_id != organization_id:
            raise HTTPException(404, "Optimization job not found")
        return job

    def cancel(self, job_id, organization_id=None):
        job = self.get(job_id, organization_id)
        if job.status in TERMINAL:
            return job
        if job.status == "finalizing":
            raise HTTPException(409, "Optimization result is being saved")
        if job.status == "queued":
            self.pending.pop(job.id, None)
            self._finish(job, "cancelled")
        elif job.status == "running":
            job.status = "cancelling"
            job.task.cancel()
        return job

    def _finish(self, job, status):
        job.status = status
        job.finished_at = now()
        self.jobs.move_to_end(job.id)
        finished = [key for key, value in self.jobs.items() if value.status in TERMINAL]
        for key in finished[:-self.max_finished]:
            self.jobs.pop(key)

    def _dispatch(self):
        while not self.closed and self.pending and len(self.active) < self.max_running:
            job_id, (execute, persist) = self.pending.popitem(last=False)
            job = self.jobs[job_id]
            self.active.add(job_id)
            job.status = "running"
            job.started_at = now()
            job.task = asyncio.create_task(self._run(job, execute, persist))
            job.task.add_done_callback(lambda task, j=job: self._done(j, task))

    async def _run(self, job, execute, persist):
        try:
            result = await execute()
            job.status = "finalizing"
            # Cancellation is rejected once the durable history write begins.
            await persist(result)
            job.result = result
            self._finish(job, "succeeded")
        except asyncio.CancelledError:
            self._finish(job, "cancelled")
            raise
        except HTTPException as exc:
            job.error = {"status_code": exc.status_code, "detail": str(exc.detail)}
            self._finish(job, "failed")
        except Exception:
            logger.error("Optimization job failed (%s)", job.id)
            job.error = {"status_code": 500, "detail": "Optimization job failed"}
            self._finish(job, "failed")

    def _done(self, job, task):
        # A task may be cancelled before its coroutine ever starts.
        if job.status not in TERMINAL:
            if task.cancelled():
                self._finish(job, "cancelled")
            else:
                job.error = {"status_code": 500, "detail": "Optimization job failed"}
                self._finish(job, "failed")
        if not task.cancelled():
            task.exception()
        job.task = None
        self.active.discard(job.id)
        self._dispatch()

    async def close(self):
        self.closed = True
        for key in list(self.pending):
            self.cancel(key, self.jobs[key].organization_id)
        tasks = []
        for key in list(self.active):
            job = self.jobs.get(key)
            if job is not None and job.task is not None:
                tasks.append(job.task)
                if job.status == "running":
                    self.cancel(key, job.organization_id)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
