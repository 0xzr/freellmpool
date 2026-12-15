"""Runner exclusion, terminal-event races and crash recovery for ``jobs run``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from freellmpool import jobs
from freellmpool.jobs import (
    JOB_KIND_ASK,
    JOB_STATUS_PENDING,
    JobError,
    JobSpec,
    JobStore,
    run_pending_jobs,
)
from freellmpool.models import Reply


class _Pool:
    def __init__(self) -> None:
        self.calls = 0

    def ask(self, prompt: str, **kwargs: Any) -> Reply:
        self.calls += 1
        return Reply(text="answer", provider_id="fake", model="m", raw={})


def _add_ask_job(path: Path) -> str:
    return JobStore(path).add(JobSpec(kind=JOB_KIND_ASK, payload={"kind": "ask", "prompt": "x"})).job_id


# ---- runner exclusion -------------------------------------------------


def test_runner_refuses_to_run_when_its_lock_cannot_be_opened(tmp_path):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    # A directory where the lock file belongs makes open() fail, as a
    # permission error would, while the journal itself stays writable.
    path.with_suffix(path.suffix + ".runner.lock").mkdir()
    pool = _Pool()

    with pytest.raises(JobError, match="runner lock"):
        run_pending_jobs(JobStore(path), pool_factory=lambda: pool)

    assert pool.calls == 0
    job = JobStore(path).get(job_id)
    assert job is not None and job.status == JOB_STATUS_PENDING


def test_runner_refuses_to_run_without_a_cross_process_lock(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    _add_ask_job(path)
    monkeypatch.setattr(jobs, "fcntl", None)
    monkeypatch.setattr(jobs, "msvcrt", None, raising=False)
    pool = _Pool()

    with pytest.raises(JobError, match="lock"):
        run_pending_jobs(JobStore(path), pool_factory=lambda: pool)

    assert pool.calls == 0


def test_runner_uses_msvcrt_locking_where_fcntl_is_missing(tmp_path, monkeypatch):
    class _FakeMsvcrt:
        LK_LOCK = 1
        LK_UNLCK = 0

        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            self.calls.append((mode, nbytes))

    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    fake = _FakeMsvcrt()
    monkeypatch.setattr(jobs, "fcntl", None)
    monkeypatch.setattr(jobs, "msvcrt", fake, raising=False)

    outcome = run_pending_jobs(JobStore(path), pool_factory=_Pool)

    assert [job.job_id for job in outcome.completed] == [job_id]
    assert fake.calls == [(fake.LK_LOCK, 1), (fake.LK_UNLCK, 1)]
