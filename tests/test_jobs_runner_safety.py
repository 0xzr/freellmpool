"""Runner exclusion, terminal-event races and crash recovery for ``jobs run``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from freellmpool import jobs, recipes
from freellmpool.artifacts import RunRecordStore
from freellmpool.jobs import (
    JOB_EVENT_CANCELLED,
    JOB_EVENT_COMPLETED,
    JOB_EVENT_QUEUED,
    JOB_EVENT_STARTED,
    JOB_KIND_ASK,
    JOB_KIND_RECIPE,
    JOB_STATUS_COMPLETED,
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


# ---- crash between saving a recipe record and journaling it ------------


class _Crash(BaseException):
    """Stands in for the runner process dying."""


def test_recovery_completes_from_the_saved_run_record_without_calling_again(
    tmp_path, monkeypatch
):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_recipe_job(path)
    record_store = _record_store(tmp_path)
    module = _RecipeModule()

    def crash(*args: Any, **kwargs: Any) -> None:
        raise _Crash

    # The runner dies while writing the report, after the run record is saved.
    monkeypatch.setattr(jobs, "write_report", crash)
    with pytest.raises(_Crash):
        run_pending_jobs(
            JobStore(path),
            pool_factory=object,
            recipes_module=module,
            record_store=record_store,
        )
    assert [event.event for event in JobStore(path).events()] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
    ]
    [saved] = record_store.records()

    reports: list[str] = []
    monkeypatch.setattr(
        jobs, "write_report", lambda record, fmt, *, store: reports.append(record.run_id)
    )
    outcome = run_pending_jobs(
        JobStore(path),
        pool_factory=object,
        recipes_module=module,
        record_store=record_store,
    )

    assert module.calls == 1
    assert [record.run_id for record in record_store.records()] == [saved.run_id]
    assert [job.job_id for job in outcome.completed] == [job_id]
    assert [event.event for event in JobStore(path).events()] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,
    ]
    final = JobStore(path).get(job_id)
    assert final is not None
    assert final.status == JOB_STATUS_COMPLETED
    assert (final.run_id, final.output, final.attempt) == (saved.run_id, "answer", 1)
    assert reports == [saved.run_id]
    assert saved.metadata["job_id"] == job_id
    assert saved.metadata["job_attempt"] == 1


def test_a_saved_record_for_another_attempt_does_not_complete_the_job(tmp_path):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_recipe_job(path)
    store = JobStore(path)
    job = store.get(job_id)
    assert job is not None
    record_store = _record_store(tmp_path)
    run = recipes.RecipeRun(recipe=recipes.get_recipe("pr-review"), output="old")
    recipes.write_recipe_record(
        run, store=record_store, metadata={"job_id": job_id, "job_attempt": 1}
    )
    # Attempt 2 was started and stranded before it saved anything.
    for attempt in (1, 2):
        store._append_event_locked(
            job_id=job_id,
            event_type=JOB_EVENT_STARTED,
            status="running",
            spec=job.spec,
            attempt=attempt,
        )
    module = _RecipeModule()

    outcome = run_pending_jobs(
        store, pool_factory=object, recipes_module=module, record_store=record_store
    )

    assert module.calls == 1
    assert [done.job_id for done in outcome.completed] == [job_id]
    final = store.get(job_id)
    assert final is not None and final.output == "answer" and final.attempt == 3


def test_recovery_defers_a_job_whose_run_records_cannot_be_read(tmp_path, monkeypatch):
    import errno

    path = tmp_path / "jobs.jsonl"
    job_id = _add_recipe_job(path)
    record_store = _record_store(tmp_path)
    module = _RecipeModule()

    def crash(*args: Any, **kwargs: Any) -> None:
        raise _Crash

    # The runner dies after saving the run record, before journaling completion.
    monkeypatch.setattr(jobs, "write_report", crash)
    with pytest.raises(_Crash):
        run_pending_jobs(
            JobStore(path),
            pool_factory=object,
            recipes_module=module,
            record_store=record_store,
        )
    monkeypatch.setattr(jobs, "write_report", lambda record, fmt, *, store: None)
    real_open = Path.open

    def unreadable_records(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == record_store.path and "r" in mode:
            raise OSError(errno.EIO, "transient read failure")
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", unreadable_records)
        outcome = run_pending_jobs(
            JobStore(path),
            pool_factory=object,
            recipes_module=module,
            record_store=record_store,
        )

    assert module.calls == 1
    assert [job.job_id for job in outcome.deferred] == [job_id]
    assert [job.job_id for job in outcome.pending] == [job_id]
    assert not outcome.completed and not outcome.failed
    assert "deferred:  1" in jobs.render_run_summary(outcome)
    assert [event.event for event in JobStore(path).events()] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
    ]

    # Once the records can be read again, the next run finishes from the record.
    outcome = run_pending_jobs(
        JobStore(path),
        pool_factory=object,
        recipes_module=module,
        record_store=record_store,
    )
    assert module.calls == 1
    assert [job.job_id for job in outcome.completed] == [job_id]
    assert not outcome.deferred
