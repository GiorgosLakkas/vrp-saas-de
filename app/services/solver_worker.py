"""Opt-in process boundary for optimization, not an untrusted-code sandbox.

Only the server constructs the private pickle files; never accept pickle data
from a client. The child receives numeric solver inputs, not HTTP/DB handles.
A startup cap and a separate active-execution cap are enforced by killing and
reaping the child, including when the awaiting request task is cancelled.
"""
from __future__ import annotations

import asyncio
import math
import logging
import os
import pickle
import sys
import tempfile
import threading
import time
from pathlib import Path
from contextvars import ContextVar

# Per API process; no distributed queue or cross-process admission control.
_SLOTS = threading.BoundedSemaphore(2)
STARTUP_TIMEOUT_SECONDS = 30.0
READY = b"ROUTEPILOT_READY\n"
logger = logging.getLogger(__name__)
# A request-local collector; no cross-job or tenant state is retained.
worker_timings = ContextVar("worker_timings", default=None)


class WorkerError(RuntimeError):
    """Worker failed without a usable result."""


class WorkerTimeout(WorkerError):
    """Worker exceeded its startup or execution limit."""


class WorkerBusy(WorkerError):
    """All local worker slots are occupied."""


def isolated_enabled() -> bool:
    return os.environ.get("ROUTEPILOT_WORKER_MODE", "thread").strip().lower() == "isolated"


async def _supervise(argv, *, execution_seconds, startup_seconds, env=None):
    """Wait for readiness, then enforce the separate active process deadline."""
    if not all(math.isfinite(t) and t > 0 for t in (execution_seconds, startup_seconds)):
        raise ValueError("Worker deadlines must be positive and finite")
    timings = worker_timings.get()
    startup_started = time.perf_counter()
    proc = None
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=None, env=env,
    ))
    try:
        # Do not abandon a subprocess creation on request cancellation.
        proc = await asyncio.shield(launch)
        try:
            async def wait_ready():
                # Native libraries can emit startup text before the handshake.
                # Do not mistake their stdout for a protocol failure.
                while True:
                    line = await proc.stdout.readline()
                    if not line or line == READY:
                        return line
            # Python 3.11 wait_for can swallow external cancellation when
            # the inner task completes concurrently. Keep the deadline in
            # this task so external cancellation reaches the cleanup below.
            async with asyncio.timeout(startup_seconds):
                ready = await wait_ready()
        except asyncio.TimeoutError as exc:
            raise WorkerTimeout("Solver worker startup timed out") from exc
        if ready != READY:
            logger.warning("Solver worker exited before readiness (return code %s)", proc.returncode)
            raise WorkerError("Solver worker did not become ready")
        if timings is not None:
            timings["worker_startup_ms"] = (time.perf_counter() - startup_started) * 1000
        active_started = time.perf_counter()
        try:
            async with asyncio.timeout(execution_seconds):
                await proc.communicate(b"1")
        except asyncio.TimeoutError as exc:
            raise WorkerTimeout("Solver worker execution timed out") from exc
        if timings is not None:
            timings["worker_active_ms"] = (time.perf_counter() - active_started) * 1000
        if proc.returncode != 0:
            logger.warning("Solver worker exited with return code %s", proc.returncode)
            raise WorkerError("Solver worker exited unsuccessfully")
    except OSError as exc:
        raise WorkerError("Solver worker could not be started") from exc
    finally:
        if proc is None:
            # A cancellation during launch still needs to reap the child.
            try:
                proc = await launch
            except (OSError, asyncio.CancelledError):
                pass
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # Drain pipes as well as waiting; wait() alone can deadlock if a
            # pipe transport is paused with unread output.
            await proc.communicate()


async def run_isolated(kind, args, kwargs, *, execution_seconds):
    """Run one known solver entry point; return its complete result or fail.

    Startup is bounded separately to allow cold JIT/cache loading. The active
    deadline includes reading inputs, solving, serializing and child exit.
    No partial result from a killed worker is accepted.
    """
    if kind not in ("fixed", "overflow"):
        raise ValueError("Unknown solver worker operation")
    if not math.isfinite(execution_seconds) or execution_seconds <= 0:
        raise WorkerTimeout("No solver execution time remains")
    if not _SLOTS.acquire(blocking=False):
        raise WorkerBusy("All local solver worker slots are busy")
    try:
        with tempfile.TemporaryDirectory(prefix="routepilot-solve-") as temp:
            input_path = Path(temp) / "input.pkl"
            output_path = Path(temp) / "output.pkl"
            # Inputs contain matrices and solver configuration only.
            with input_path.open("wb") as file:
                pickle.dump((kind, args, kwargs), file, protocol=pickle.HIGHEST_PROTOCOL)
            env = dict(os.environ)
            env.update({k: "1" for k in (
                "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
            )})
            await _supervise(
                [sys.executable, "-m", "app.services.solver_worker",
                 str(input_path), str(output_path)],
                execution_seconds=execution_seconds,
                startup_seconds=STARTUP_TIMEOUT_SECONDS,
                env=env,
            )
            try:
                with output_path.open("rb") as file:
                    return pickle.load(file)
            except (OSError, EOFError, pickle.UnpicklingError, AttributeError,
                    ImportError, ValueError) as exc:
                raise WorkerError("Solver worker returned no valid result") from exc
    finally:
        _SLOTS.release()


def main():
    # Import the numerical stack only inside the child execution entry point.
    from app.solver.engine import SolverEngine, warmup_solver
    from app.services.overflow import plan_heterogeneous_overflow

    input_path, output_path = map(Path, sys.argv[1:])
    warmup_solver()
    sys.stdout.buffer.write(READY)
    sys.stdout.buffer.flush()
    if sys.stdin.buffer.read(1) != b"1":
        return 2
    with input_path.open("rb") as file:
        kind, args, kwargs = pickle.load(file)
    if kind == "fixed":
        engine = SolverEngine(*args, **kwargs)
        result = engine.solve(), engine.stats.initial_distance
    elif kind == "overflow":
        budget = kwargs.pop("budget_seconds")
        result = plan_heterogeneous_overflow(
            *args, deadline=time.perf_counter() + budget, **kwargs,
        )
    else:
        return 2
    with output_path.open("wb") as file:
        pickle.dump(result, file, protocol=pickle.HIGHEST_PROTOCOL)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # No input values, paths, coordinates or raw exception text in logs.
        # The exception type and Python source locations diagnose startup
        # failures without returning internal details to the HTTP client.
        import traceback
        frames = traceback.extract_tb(exc.__traceback__)
        locations = " -> ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)
        print(f"Solver worker error: {type(exc).__name__}: {locations}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
