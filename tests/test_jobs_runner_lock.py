"""Concurrent ``jobs run`` invocations must never execute the same job twice."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from freellmpool.jobs import (
    JOB_EVENT_COMPLETED,
    JOB_EVENT_QUEUED,
    JOB_EVENT_STARTED,
    JOB_KIND_ASK,
    JOB_STATUS_COMPLETED,
    JobSpec,
    JobStore,
    fcntl,
    run_pending_jobs,
)
from freellmpool.models import Reply

pytestmark = pytest.mark.skipif(fcntl is None, reason="runner lock needs POSIX flock")


class _GatedPool:
    """With ``gated``, the first ``ask`` blocks until released; others return at once."""

    def __init__(self, *, gated: bool = True) -> None:
        self.calls = 0
        self.gated = gated
        self.entered = threading.Event()
        self.release = threading.Event()

    def ask(self, prompt: str, **kwargs: Any) -> Reply:
        self.calls += 1
        if self.gated and self.calls == 1:
            self.entered.set()
            assert self.release.wait(10)
        return Reply(text=f"reply-{self.calls}", provider_id="fake", model="m", raw={})


def _add_ask_job(path: Path) -> str:
    store = JobStore(path)
    return store.add(JobSpec(kind=JOB_KIND_ASK, payload={"kind": "ask", "prompt": "x"})).job_id


def test_second_runner_waits_instead_of_reexecuting_a_running_job(tmp_path):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    pool = _GatedPool()
    outcomes: dict[str, Any] = {}

    def run(name: str) -> None:
        outcomes[name] = run_pending_jobs(JobStore(path), pool_factory=lambda: pool)

    first = threading.Thread(target=run, args=("first",))
    first.start()
    assert pool.entered.wait(10)
    # Runner B starts while runner A is still waiting on the provider. Before
    # the runner lock, B treated A's ``running`` job as stranded and ran it.
    second = threading.Thread(target=run, args=("second",))
    second.start()
    second.join(0.3)
    assert second.is_alive(), "second runner should wait for the running job"
    pool.release.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()

    assert pool.calls == 1
    events = [event for event in JobStore(path).events() if event.job_id == job_id]
    assert [event.event for event in events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,
    ]
    assert [job.job_id for job in outcomes["first"].completed] == [job_id]
    assert outcomes["second"].completed == ()
    assert outcomes["second"].failed == ()


def test_cancel_does_not_wait_for_the_runner_lock(tmp_path):
    path = tmp_path / "jobs.jsonl"
    store = JobStore(path)
    job_id = _add_ask_job(path)
    with store._runner_lock():
        assert store.cancel(job_id).status == "cancelled"


def test_leftover_runner_lock_file_does_not_block_stranded_recovery(tmp_path):
    path = tmp_path / "jobs.jsonl"
    store = JobStore(path)
    job_id = _add_ask_job(path)
    job = store.get(job_id)
    assert job is not None
    store._append_event_locked(
        job_id=job_id,
        event_type=JOB_EVENT_STARTED,
        status="running",
        spec=job.spec,
        attempt=1,
    )
    # A crashed runner leaves the lock *file* behind but not the lock.
    path.with_suffix(path.suffix + ".runner.lock").write_text("")

    outcome = run_pending_jobs(store, pool_factory=lambda: _GatedPool(gated=False))

    assert [done.job_id for done in outcome.completed] == [job_id]
    final = store.get(job_id)
    assert final is not None and final.status == JOB_STATUS_COMPLETED
    assert final.attempt == 2


def test_runner_killed_mid_job_is_recovered_by_the_next_runner(tmp_path):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    src = Path(__import__("freellmpool").__file__).resolve().parents[1]
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys, time\n"
                f"sys.path.insert(0, {str(src)!r})\n"
                "from freellmpool.jobs import JobStore\n"
                f"store = JobStore({str(path)!r})\n"
                f"job = store.get({job_id!r})\n"
                "with store._runner_lock():\n"
                "    store._append_event_locked(job_id=job.job_id, event_type='started',\n"
                "        status='running', spec=job.spec, attempt=1)\n"
                "    print('ready', flush=True)\n"
                "    time.sleep(60)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        os.kill(child.pid, signal.SIGKILL)
        child.wait(10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(10)

    outcome = run_pending_jobs(JobStore(path), pool_factory=lambda: _GatedPool(gated=False))

    assert [done.job_id for done in outcome.completed] == [job_id]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in rows] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,
    ]
    assert rows[2]["attempt_metadata"]["resumed"] is True

