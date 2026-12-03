"""The background transfer queue (no GUI code, so it can be tested without Qt widgets).

Jobs run one at a time by default in a worker thread. Each job is a function
``run(job, context)`` supplied by the caller, so the queue knows nothing about
SFTP. Listeners are told about every change through ``on_change`` (called from
the worker thread; the GUI marshals it to its own thread).
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from lxscp.core import ErrorCallback, TransferAborted, TransferCancelled, TransferResult, error_text

QUEUED, RUNNING, PAUSED, DONE, FAILED, CANCELLED = "Queued", "Running", "Paused", "Done", "Failed", "Cancelled"
FINISHED = (DONE, FAILED, CANCELLED)
UPLOAD, DOWNLOAD, DELETE = "upload", "download", "delete"

_ids = itertools.count(1)


class JobContext:
    """What a running job gets: progress reporting (which also honours pause and cancel) and error handling."""

    def __init__(self, queue: "TransferQueue", job: "TransferJob"):
        self._queue = queue
        self.job = job
        self.cancel_event = job.cancel_event
        self._last_report = 0.0

    def progress(self, done: int, total: int, name: str) -> None:
        job = self.job
        job.done_bytes, job.total_bytes, job.current = done, total, name
        self._queue._wait_while_paused(job)
        if job.cancel_event.is_set():
            raise TransferCancelled()
        job._update_speed()
        now = time.monotonic()
        if done >= total or now - self._last_report >= 0.1:
            self._last_report = now
            self._queue._changed(job)

    def on_error(self, path: str, error: BaseException) -> str:
        """Ask what to do about a failed file (Retry/Skip/Skip all/Abort)."""
        handler = self._queue.on_error
        if handler is None:
            raise error
        return handler(self.job, path, error)

    @property
    def error_callback(self) -> Optional[ErrorCallback]:
        return self.on_error if self._queue.on_error is not None else None


@dataclass(eq=False)
class TransferJob:
    kind: str  # UPLOAD, DOWNLOAD or DELETE
    sources: List[str]
    destination: str
    run: Callable[["TransferJob", JobContext], object]
    # Called (through the queue's on_finished) once the job is Done, Failed or Cancelled.
    on_finished: Optional[Callable[["TransferJob"], None]] = None
    label: str = ""
    id: int = field(default_factory=lambda: next(_ids))
    status: str = QUEUED
    done_bytes: int = 0
    total_bytes: int = 0
    current: str = ""
    speed: float = 0.0  # bytes per second
    result: object = None
    error: Optional[BaseException] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    paused: bool = False
    _resume: threading.Event = field(default_factory=threading.Event)
    _started: float = 0.0
    _active_time: float = 0.0

    def __post_init__(self):
        self._resume.set()

    @property
    def finished(self) -> bool:
        return self.status in FINISHED

    @property
    def fraction(self) -> float:
        if self.status == DONE:
            return 1.0
        return self.done_bytes / self.total_bytes if self.total_bytes else 0.0

    @property
    def message(self) -> str:
        """A short status text: the error, or what was skipped."""
        if self.status == FAILED and self.error is not None:
            return error_text(self.error)
        if isinstance(self.result, TransferResult) and (self.result.skipped or self.result.left_alone):
            return self.result.summary().split(".")[0]
        return ""

    def _reset(self) -> None:
        self.status = QUEUED
        self.done_bytes = self.total_bytes = 0
        self.current = ""
        self.speed = 0.0
        self.result = self.error = None
        self.cancel_event = threading.Event()
        self.paused = False
        self._resume.set()

    def _update_speed(self) -> None:
        elapsed = self._active_time + (time.monotonic() - self._started if self._started else 0.0)
        if elapsed > 0.2:
            self.speed = self.done_bytes / elapsed


class TransferQueue:
    """Runs TransferJobs in the background, ``max_parallel`` at a time (1 by default)."""

    def __init__(self, on_change: Optional[Callable[[TransferJob], None]] = None,
                 on_error: Optional[Callable[[TransferJob, str, BaseException], str]] = None,
                 on_finished: Optional[Callable[[TransferJob], None]] = None,
                 max_parallel: int = 1,
                 on_removed: Optional[Callable[[TransferJob], None]] = None,
                 max_finished: int = 200):
        self.on_change = on_change
        self.on_error = on_error
        # How job.on_finished is invoked; the GUI passes a function that calls it on its own thread.
        self.on_finished = on_finished
        # Told about jobs dropped from the list because too many finished ones were kept.
        self.on_removed = on_removed
        self.max_finished = max(1, max_finished)
        self.max_parallel = max(1, max_parallel)
        self._jobs: List[TransferJob] = []
        self._cond = threading.Condition()
        self._threads: List[threading.Thread] = []
        self._running = 0
        self._closed = False

    # -- queries -------------------------------------------------------------

    @property
    def jobs(self) -> List[TransferJob]:
        with self._cond:
            return list(self._jobs)

    def active_jobs(self) -> List[TransferJob]:
        """Jobs that are queued, running or paused."""
        return [j for j in self.jobs if not j.finished]

    def is_idle(self) -> bool:
        with self._cond:
            return self._running == 0 and not any(j.status == QUEUED for j in self._jobs)

    def overall_progress(self):
        """(bytes done, bytes total, number of unfinished jobs) over the unfinished jobs."""
        active = self.active_jobs()
        return sum(j.done_bytes for j in active), sum(j.total_bytes for j in active), len(active)

    # -- changes -------------------------------------------------------------

    def add(self, job: TransferJob, front: bool = False) -> TransferJob:
        """Queue a job; ``front`` puts it before every other waiting job (e.g. saving an edited file)."""
        with self._cond:
            if self._closed:
                raise RuntimeError("The transfer queue is closed.")
            if front:
                index = next((i for i, j in enumerate(self._jobs) if j.status in (QUEUED, PAUSED)), len(self._jobs))
                self._jobs.insert(index, job)
            else:
                self._jobs.append(job)
            self._start_threads()
            self._cond.notify_all()
        self._changed(job)
        return job

    def pause(self, job: TransferJob) -> None:
        with self._cond:
            if job.finished or job.paused:
                return
            job.paused = True
            job._resume.clear()
            if job.status == QUEUED:
                job.status = PAUSED
        self._changed(job)

    def resume(self, job: TransferJob) -> None:
        with self._cond:
            if not job.paused:
                return
            job.paused = False
            if job.status == PAUSED and not job._started:
                job.status = QUEUED
            job._resume.set()
            self._cond.notify_all()
        self._changed(job)

    def cancel(self, job: TransferJob) -> None:
        with self._cond:
            if job.finished:
                return
            job.cancel_event.set()
            job._resume.set()  # a paused job has to wake up to notice
            if job.status in (QUEUED, PAUSED) and not job._started:
                job.status = CANCELLED
                notify_finished = True
            else:
                notify_finished = False
        self._changed(job)
        if notify_finished:
            self._finished(job)

    def cancel_all(self) -> None:
        for job in self.active_jobs():
            self.cancel(job)

    def retry(self, job: TransferJob) -> None:
        """Run a failed or cancelled job again, at the end of the queue."""
        with self._cond:
            if job.status not in (FAILED, CANCELLED):
                return
            self._jobs.remove(job)
            job._reset()
            job._started = job._active_time = 0.0
            self._jobs.append(job)
            self._start_threads()
            self._cond.notify_all()
        self._changed(job)

    def _trim_finished(self) -> List[TransferJob]:
        """Forget the oldest finished jobs beyond ``max_finished``, so a long session doesn't grow
        without bound. Successful jobs go first; failed and cancelled ones stay longer for Retry."""
        with self._cond:
            finished = [j for j in self._jobs if j.finished]
            excess = len(finished) - self.max_finished
            if excess <= 0:
                return []
            done = [j for j in finished if j.status == DONE]
            others = [j for j in finished if j.status != DONE]
            drop = (done + others)[:excess]
            dropped = set(map(id, drop))
            self._jobs = [j for j in self._jobs if id(j) not in dropped]
        for job in drop:
            job.run = job.on_finished = None  # release the closures (paths, sessions, callbacks)
        return drop

    def clear_completed(self) -> List[TransferJob]:
        with self._cond:
            removed = [j for j in self._jobs if j.status == DONE]
            self._jobs = [j for j in self._jobs if j.status != DONE]
        return removed

    def close(self, timeout: float = 5.0) -> None:
        """Cancel everything and stop the worker threads."""
        self.cancel_all()
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        for thread in list(self._threads):
            thread.join(timeout)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until nothing is queued or running (for scripts and tests without an event loop)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._running or any(j.status == QUEUED for j in self._jobs):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    # -- worker ----------------------------------------------------------------

    def _start_threads(self) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        while len(self._threads) < self.max_parallel:
            thread = threading.Thread(target=self._work, name="lxscp-transfers", daemon=True)
            self._threads.append(thread)
            thread.start()

    def _next_job(self) -> Optional[TransferJob]:
        with self._cond:
            while True:
                if self._closed:
                    return None
                job = next((j for j in self._jobs if j.status == QUEUED), None)
                if job is not None:
                    job.status = RUNNING
                    job._started = time.monotonic()
                    self._running += 1
                    return job
                self._cond.wait()

    def _work(self) -> None:
        while True:
            job = self._next_job()
            if job is None:
                return
            self._changed(job)
            try:
                job.result = job.run(job, JobContext(self, job))
                status = DONE
            except TransferCancelled as exc:
                job.result = exc.result
                status = CANCELLED
            except TransferAborted as exc:
                job.result, job.error = exc.result, exc
                status = FAILED
            except BaseException as exc:  # noqa: BLE001 - shown in the queue
                job.error = exc
                status = FAILED
            with self._cond:
                job._active_time += time.monotonic() - job._started
                job.status = status
            # Report the result before counting the job as no longer running, so anyone waiting
            # for the queue to go idle also sees the result delivered.
            self._changed(job)
            self._finished(job)
            for removed in self._trim_finished():
                self._notify(self.on_removed, removed)
            with self._cond:
                self._running -= 1
                self._cond.notify_all()

    def _wait_while_paused(self, job: TransferJob) -> None:
        if not job.paused:
            return
        with self._cond:
            job._active_time += time.monotonic() - job._started
            job.status = PAUSED
        self._changed(job)
        while job.paused and not job.cancel_event.is_set():
            job._resume.wait(0.2)
        with self._cond:
            job._started = time.monotonic()
            if job.status == PAUSED:
                job.status = RUNNING
        self._changed(job)

    @staticmethod
    def _notify(callback, job: TransferJob) -> None:
        """Call a listener without letting its failure kill the worker thread.

        A listener can disappear while a job is still reporting (e.g. its tab was closed and
        the Qt object behind the callback deleted); the job must still wind down cleanly.
        """
        if callback is None:
            return
        try:
            callback(job)
        except RuntimeError:
            pass

    def _changed(self, job: TransferJob) -> None:
        self._notify(self.on_change, job)

    def _finished(self, job: TransferJob) -> None:
        if job.on_finished is None:
            return
        self._notify(self.on_finished if self.on_finished is not None else job.on_finished, job)
