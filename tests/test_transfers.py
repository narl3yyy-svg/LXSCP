"""The transfer queue on its own (no Qt)."""

import threading
import time

import pytest

from lxscp.core import SKIP, TransferAborted, TransferCancelled, TransferResult
from lxscp.transfers import (
    CANCELLED,
    DONE,
    FAILED,
    PAUSED,
    QUEUED,
    RUNNING,
    UPLOAD,
    TransferJob,
    TransferQueue,
)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    raise AssertionError("condition not reached")


def job(run, name="f", **kwargs):
    return TransferJob(UPLOAD, [f"/local/{name}"], "/remote", run, **kwargs)


def recorder(order, name):
    def run(job, ctx):
        order.append(name)
        return TransferResult(copied=1, total=1)
    return run


def blocking(gate, started=None):
    """A job that reports progress until ``gate`` is set (so it can be paused and cancelled)."""
    def run(job, ctx):
        if started is not None:
            started.set()
        done = 0
        while not gate.is_set():
            done = min(done + 10, 90)
            ctx.progress(done, 100, "file")
            time.sleep(0.01)
        ctx.progress(100, 100, "file")
        return TransferResult(copied=1, total=1)
    return run


@pytest.fixture
def queue():
    q = TransferQueue()
    yield q
    q.close()


def test_jobs_run_one_at_a_time_in_order(queue):
    order = []
    running = []
    lock = threading.Lock()

    def run_named(name):
        def run(job, ctx):
            with lock:
                running.append(name)
                assert len(running) == 1  # never two at once
            time.sleep(0.02)
            order.append(name)
            with lock:
                running.remove(name)
        return run

    jobs = [queue.add(job(run_named(n), n)) for n in "abc"]
    assert queue.wait_idle()
    assert order == ["a", "b", "c"] and all(j.status == DONE for j in jobs)


def test_front_jumps_the_queue(queue):
    gate, started, order = threading.Event(), threading.Event(), []
    first = queue.add(job(blocking(gate, started), "first"))
    started.wait(2)
    queue.add(job(recorder(order, "normal"), "normal"))
    queue.add(job(recorder(order, "urgent"), "urgent"), front=True)
    gate.set()
    assert queue.wait_idle()
    assert first.status == DONE and order == ["urgent", "normal"]


def test_pause_and_resume_running_and_queued(queue):
    gate, started, order = threading.Event(), threading.Event(), []
    running = queue.add(job(blocking(gate, started), "running"))
    waiting = queue.add(job(recorder(order, "waiting"), "waiting"))
    started.wait(2)
    queue.pause(waiting)
    assert waiting.status == PAUSED
    queue.pause(running)
    wait_for(lambda: running.status == PAUSED)
    gate.set()
    time.sleep(0.1)
    assert running.status == PAUSED  # stays put while paused
    queue.resume(running)
    wait_for(lambda: running.status == DONE)
    time.sleep(0.05)
    assert waiting.status == PAUSED and order == []  # a paused queued job is not started
    queue.resume(waiting)
    assert waiting.status in (QUEUED, RUNNING, DONE)
    assert queue.wait_idle() and order == ["waiting"]


def test_cancel_queued_and_running(queue):
    gate, started = threading.Event(), threading.Event()
    finished = []
    running = queue.add(job(blocking(gate, started), "running", on_finished=finished.append))
    waiting = queue.add(job(recorder([], "waiting"), "waiting", on_finished=finished.append))
    started.wait(2)
    queue.cancel(waiting)
    assert waiting.status == CANCELLED
    queue.cancel(running)
    assert queue.wait_idle()
    assert running.status == CANCELLED and set(finished) == {running, waiting}


def test_cancel_paused_running_job(queue):
    gate, started = threading.Event(), threading.Event()
    running = queue.add(job(blocking(gate, started)))
    started.wait(2)
    queue.pause(running)
    wait_for(lambda: running.status == PAUSED)
    queue.cancel(running)
    assert queue.wait_idle() and running.status == CANCELLED


def test_failure_retry_and_clear_completed(queue):
    attempts = []

    def flaky(job, ctx):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("connection reset")
        return TransferResult(copied=1, total=1)

    j = queue.add(job(flaky))
    assert queue.wait_idle()
    assert j.status == FAILED and "connection reset" in j.message
    queue.retry(j)
    assert queue.wait_idle() and j.status == DONE and j.error is None
    other = queue.add(job(lambda job, ctx: (_ for _ in ()).throw(TransferCancelled())))
    assert queue.wait_idle() and other.status == CANCELLED
    assert queue.clear_completed() == [j]
    assert queue.jobs == [other]  # cancelled jobs stay until retried or cleared by the user


def test_aborted_batch_keeps_partial_result(queue):
    partial = TransferResult(copied=2, total=5)
    j = queue.add(job(lambda job, ctx: (_ for _ in ()).throw(TransferAborted(partial, OSError("disk full")))))
    assert queue.wait_idle()
    assert j.status == FAILED and j.result is partial and "disk full" in j.message


def test_progress_speed_and_overall(queue):
    gate, started = threading.Event(), threading.Event()
    changes = []
    queue.on_change = changes.append
    j = queue.add(job(blocking(gate, started)))
    started.wait(2)
    wait_for(lambda: j.done_bytes > 0)
    done, total, count = queue.overall_progress()
    assert total == 100 and 0 < done <= 100 and count == 1
    time.sleep(0.3)
    gate.set()
    assert queue.wait_idle()
    assert j.fraction == 1.0 and j.speed > 0 and j in changes
    assert queue.overall_progress() == (0, 0, 0)


def test_errors_are_routed_to_on_error(queue):
    asked = []
    queue.on_error = lambda j, path, exc: asked.append((j, path)) or SKIP

    def run(job, ctx):
        return ctx.error_callback("/local/bad", OSError("nope"))

    j = queue.add(job(run))
    assert queue.wait_idle() and asked == [(j, "/local/bad")] and j.result == SKIP


def test_without_on_error_the_error_is_raised(queue):
    def run(job, ctx):
        assert ctx.error_callback is None
        return ctx.on_error("/x", OSError("boom"))

    j = queue.add(job(run))
    assert queue.wait_idle() and j.status == FAILED and "boom" in j.message


def test_closed_queue_refuses_jobs():
    q = TransferQueue()
    q.close()
    with pytest.raises(RuntimeError):
        q.add(job(recorder([], "x")))


# -- memory and stability ----------------------------------------------------------------------


def test_finished_jobs_are_trimmed_oldest_successes_first():
    removed = []
    q = TransferQueue(on_removed=removed.append, max_finished=3)
    try:
        failed = q.add(job(lambda j, c: (_ for _ in ()).throw(OSError("x")), "failed"))
        done = [q.add(job(recorder([], f"d{i}"), f"d{i}")) for i in range(4)]
        assert q.wait_idle()
        assert failed in q.jobs  # failed jobs are kept longer, for Retry
        assert removed == done[:2] and len(q.jobs) == 3
        assert all(j.run is None for j in removed)  # closures released
    finally:
        q.close()


def test_listener_errors_do_not_kill_the_worker():
    def gone(_job):
        raise RuntimeError("wrapped C/C++ object has been deleted")

    q = TransferQueue(on_change=gone)
    try:
        first = q.add(job(recorder([], "a"), "a"))
        second = q.add(job(recorder([], "b"), "b"))
        assert q.wait_idle() and first.status == DONE and second.status == DONE
    finally:
        q.close()


def test_results_are_delivered_before_the_queue_reports_idle():
    delivered = []
    q = TransferQueue(on_finished=lambda j: (time.sleep(0.05), delivered.append(j)))
    try:
        j = q.add(job(recorder([], "a"), "a", on_finished=lambda _j: None))
        assert q.wait_idle() and delivered == [j]
    finally:
        q.close()


def test_close_without_waiting_stops_the_thread():
    gate, started = threading.Event(), threading.Event()
    q = TransferQueue()
    j = q.add(job(blocking(gate, started)))
    started.wait(2)
    q.close(timeout=0)
    wait_for(lambda: not any(t.is_alive() for t in q._threads))
    assert j.status == CANCELLED
