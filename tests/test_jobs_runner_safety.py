"""Runner exclusion, terminal-event races and crash recovery for ``jobs run``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from freellmpool import jobs, recipes
from freellmpool.artifacts import RunRecordStore
from freellmpool.jobs import (
    JOB_EVENT_CANCELLED,
    JOB_EVENT_QUEUED,
    JOB_EVENT_STARTED,
    JOB_KIND_ASK,
    JOB_KIND_RECIPE,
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


def _add_recipe_job(path: Path) -> str:
    payload = {"kind": "recipe", "recipe": "pr-review", "prompt": "x"}
    return JobStore(path).add(JobSpec(kind=JOB_KIND_RECIPE, payload=payload)).job_id


def _record_store(tmp_path: Path) -> RunRecordStore:
    return RunRecordStore(tmp_path / "records.jsonl", reports_dir=tmp_path / "reports")


class _RecipeModule:
    """Real recipe and run-record code around a fake provider call."""

    def __init__(self, on_record: Any = None) -> None:
        self.calls = 0
        self.on_record = on_record

    def get_recipe(self, name: str) -> recipes.Recipe:
        return recipes.get_recipe(name)

    def collect_recipe_input(self, recipe: Any, *, prompt: str, **kwargs: Any) -> Any:
        return prompt, None

    def run_recipe(self, pool: Any, recipe: recipes.Recipe, **kwargs: Any) -> Any:
        self.calls += 1
        return recipes.RecipeRun(
            recipe=recipe, output="answer", provider_id="fake", model="m", prompt="p"
        )

    def write_recipe_record(self, run: recipes.RecipeRun, **kwargs: Any) -> Any:
        if self.on_record is not None:
            self.on_record()
        return recipes.write_recipe_record(run, **kwargs)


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


# ---- cancellation racing the terminal append --------------------------


def test_cancel_after_the_last_state_check_is_counted_as_cancelled(tmp_path):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_recipe_job(path)
    store = JobStore(path)
    # write_recipe_record runs after the runner's last state check and
    # before it appends ``completed``: cancel the job right there.
    module = _RecipeModule(on_record=lambda: store.cancel(job_id))

    outcome = run_pending_jobs(
        store,
        pool_factory=object,
        recipes_module=module,
        record_store=_record_store(tmp_path),
    )

    assert [job.job_id for job in outcome.cancelled] == [job_id]
    assert outcome.completed == ()
    assert [event.event for event in store.events()] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_CANCELLED,
    ]


def test_cancel_before_a_failure_is_recorded_is_counted_as_cancelled(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    store = JobStore(path)

    class _FailingPool:
        def ask(self, prompt: str, **kwargs: Any) -> Reply:
            raise RuntimeError("provider down")

    real_safe_error = jobs._safe_error

    def cancel_then_describe(exc: BaseException) -> str:
        store.cancel(job_id)  # lands after the runner's last state check
        return real_safe_error(exc)

    monkeypatch.setattr(jobs, "_safe_error", cancel_then_describe)

    outcome = run_pending_jobs(store, pool_factory=_FailingPool)

    assert [job.job_id for job in outcome.cancelled] == [job_id]
    assert outcome.failed == ()
    assert outcome.consecutive_failures == 0
    assert [event.event for event in store.events()] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_CANCELLED,
    ]
