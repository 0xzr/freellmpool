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


def test_recovery_reads_back_only_to_latest_completed_matching_attempt(tmp_path, monkeypatch):
    import json

    store = _record_store(tmp_path)
    meta = {"job_id": "demo", "job_attempt": 1}
    for i in range(24):
        store.append_new(kind="recipe", title=f"old {i}", metadata=meta)
    latest = store.append_new(kind="recipe", title="saved", metadata=meta)
    store.append_new(kind="recipe", title="failed", metadata=meta, status="failed")
    store.append_new(kind="recipe", title="new attempt", metadata={**meta, "job_attempt": 2})
    store.append_new(kind="recipe", title="other", metadata={**meta, "job_id": "other"})

    calls = 0
    loads = json.loads

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return loads(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counted)
    assert jobs._saved_run_record(store, "demo", 1) == latest
    assert calls == 4


def test_recovery_still_supports_injected_records_only_stores(tmp_path):
    store = _record_store(tmp_path)
    meta = {"job_id": "demo", "job_attempt": 1}
    store.append_new(kind="recipe", title="first", metadata=meta)
    latest = store.append_new(kind="recipe", title="second", metadata=meta)

    class RecordsOnly:
        def records(self, *, strict):
            assert strict
            return store.records(strict=True)

    assert jobs._saved_run_record(RecordsOnly(), "demo", 1) == latest
    assert jobs._saved_run_record(RecordsOnly(), "missing", 1) is None


def test_restoring_a_saved_partial_recipe_keeps_the_finish_reason(tmp_path):
    store = JobStore(tmp_path / "jobs.jsonl")
    job_id = _add_recipe_job(store.path)
    job = store.get(job_id)
    store._append_event_locked(
        job_id=job_id, event_type=JOB_EVENT_STARTED, status="running", spec=job.spec, attempt=1,
    )
    records = _record_store(tmp_path)
    run = recipes.RecipeRun(
        recipe=recipes.get_recipe("pr-review"), output="draft", finish_reason="length"
    )
    recipes.write_recipe_record(run, store=records, metadata={"job_id": job_id, "job_attempt": 1})
    outcome = run_pending_jobs(store, pool_factory=lambda: pytest.fail("redispatch"), record_store=records)
    [finished] = outcome.completed
    assert finished.output == "draft" and finished.attempt_metadata["finish_reason"] == "length"


def test_jobs_cli_reports_deferred_recovery_and_can_retry(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    store = JobStore()
    job_id = _add_recipe_job(store.path)
    job = store.get(job_id)
    store._append_event_locked(
        job_id=job_id, event_type=JOB_EVENT_STARTED, status="running", spec=job.spec, attempt=1,
    )
    records = _record_store(tmp_path)
    result = recipes.RecipeRun(recipe=recipes.get_recipe("pr-review"), output="saved")
    recipes.write_recipe_record(
        result, store=records, metadata={"job_id": job_id, "job_attempt": 1}
    )

    def no_dispatch():
        pytest.fail("a saved attempt must not be dispatched twice")

    monkeypatch.setattr(jobs, "_default_pool_factory", lambda _: no_dispatch)
    before = store.path.read_bytes()
    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(tmp_path))  # not a readable journal
    assert main(["jobs", "run"]) == 3
    assert "deferred:  1" in capsys.readouterr().out
    assert store.path.read_bytes() == before

    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(records.path))
    assert main(["jobs", "run"]) == 0
    assert store.get(job_id).output == "saved"
    assert len(store.events()) == 3


@pytest.mark.parametrize("kind", ["ask", "recipe"])
@pytest.mark.parametrize("after", [False, True], ids=["before", "on-close"])
def test_job_completion_survives_a_transient_journal_error(tmp_path, monkeypatch, kind, after):
    path = tmp_path / "jobs.jsonl"
    (_add_ask_job if kind == "ask" else _add_recipe_job)(path)
    pool, module = _Pool(), _RecipeModule()
    records = _record_store(tmp_path)
    append = JobStore._append_locked
    failed = False

    def interrupt(self, event):
        nonlocal failed
        if event.event == JOB_EVENT_COMPLETED and not failed:
            failed = True
            if after:
                append(self, event)
            raise OSError("temporary journal error")
        return append(self, event)

    monkeypatch.setattr(JobStore, "_append_locked", interrupt)
    outcome = run_pending_jobs(
        JobStore(path), pool_factory=lambda: pool, recipes_module=module, record_store=records,
    )
    assert failed and pool.calls + module.calls == 1
    assert not outcome.failed and not outcome.deferred
    [result] = outcome.completed
    assert result.output == "answer" and result.attempt == 1
    assert [event.event for event in JobStore(path).events()] == [
        JOB_EVENT_QUEUED, JOB_EVENT_STARTED, JOB_EVENT_COMPLETED,
    ]
    assert len(records.records()) == int(kind == "recipe")


@pytest.mark.parametrize("after", [False, True], ids=["before", "on-close"])
def test_job_resolves_a_transient_record_write_without_duplicate_records(
    tmp_path, monkeypatch, after
):
    path = tmp_path / "jobs.jsonl"
    _add_recipe_job(path)
    records = _record_store(tmp_path)
    module = _RecipeModule()
    append = records.append_new
    failed = False

    def interrupt(**kwargs):
        nonlocal failed
        if not failed:
            failed = True
            if after:
                append(**kwargs)
            raise OSError("temporary result write error")
        return append(**kwargs)

    monkeypatch.setattr(records, "append_new", interrupt)
    outcome = run_pending_jobs(
        JobStore(path), pool_factory=object, recipes_module=module, record_store=records,
    )
    assert failed and module.calls == 1
    [result] = outcome.completed
    [saved] = records.records()
    assert result.run_id == saved.run_id
    assert result.output == saved.output == "answer"


def test_saved_result_outlives_queue_write_outage(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    _add_recipe_job(path)
    module = _RecipeModule()
    records = _record_store(tmp_path)
    append = JobStore._append_locked

    def interrupt(self, event):
        if event.event == JOB_EVENT_COMPLETED:
            raise OSError("temporarily unable to log completion")
        return append(self, event)

    def run():
        return run_pending_jobs(
            JobStore(path), pool_factory=object, recipes_module=module, record_store=records,
        )

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_append_locked", interrupt)
        for _ in range(2):
            attempt = run()
            assert not attempt.failed and len(attempt.deferred) == 1
    [result] = run().completed
    [saved] = records.records()
    assert result.run_id == saved.run_id
    assert result.output == "answer" and result.attempt == 1
    assert module.calls == 1


def test_ambiguous_recipe_write_defers_before_dispatching_more_jobs(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    first = _add_recipe_job(path)
    later = _add_ask_job(path)
    module = _RecipeModule()
    pool = _Pool()
    records = _record_store(tmp_path)
    append = records.append_new

    def close_error(**kwargs):
        append(**kwargs)
        raise OSError("local result closed with an error")

    def unreadable(*args, **kwargs):
        raise OSError("cannot confirm whether the result was written")

    def run():
        return run_pending_jobs(
            JobStore(path), pool_factory=lambda: pool, recipes_module=module, record_store=records,
        )

    with monkeypatch.context() as patch:
        patch.setattr(records, "append_new", close_error)
        patch.setattr(records, "latest_matching", unreadable)
        outcome = run()
        assert [job.job_id for job in outcome.deferred] == [first]
        assert not outcome.failed and pool.calls == 0
    assert [job.job_id for job in run().completed] == [first, later]
    assert module.calls == pool.calls == len(records.records()) == 1


def test_cancel_between_completion_retries_still_wins(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    pool = _Pool()
    append = JobStore._append_event_locked
    interrupted = False

    def interrupt(self, **kwargs):
        nonlocal interrupted
        if kwargs["event_type"] == JOB_EVENT_COMPLETED and not interrupted:
            interrupted = True
            JobStore(path).cancel(job_id)
            raise OSError("queue write unavailable")
        return append(self, **kwargs)

    monkeypatch.setattr(JobStore, "_append_event_locked", interrupt)
    outcome = run_pending_jobs(JobStore(path), pool_factory=lambda: pool)
    assert [job.job_id for job in outcome.cancelled] == [job_id]
    assert pool.calls == 1 and not outcome.completed and not outcome.failed
    assert [event.event for event in JobStore(path).events()] == [
        JOB_EVENT_QUEUED, JOB_EVENT_STARTED, JOB_EVENT_CANCELLED,
    ]


@pytest.mark.parametrize("kind", ["ask", "recipe"])
def test_job_survives_a_missed_queue_read_after_the_answer(tmp_path, monkeypatch, kind):
    path = tmp_path / "jobs.jsonl"
    (_add_ask_job if kind == "ask" else _add_recipe_job)(path)
    pool = _Pool()
    module = _RecipeModule()
    records = _record_store(tmp_path)
    original = Path.open
    missed = False

    def interrupt(self, mode="r", *args, **kwargs):
        nonlocal missed
        if self == path and mode == "rb" and (pool.calls or module.calls) and not missed:
            missed = True
            raise OSError("temporary local queue read error")
        return original(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", interrupt)
    outcome = run_pending_jobs(
        JobStore(path), pool_factory=lambda: pool, recipes_module=module, record_store=records,
    )
    assert missed and pool.calls + module.calls == 1
    [result] = outcome.completed
    assert result.output == "answer" and result.attempt == 1
    assert len(records.records()) == int(kind == "recipe")


def test_partial_replay_resets_before_retry_and_gives_up_if_still_unreadable(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    job_id = _add_ask_job(path)
    cursor = jobs._JobReplay()
    cursor.refresh(path)
    JobStore(path).cancel(job_id)
    events = cursor.events
    reads = 0

    def partial(path):
        nonlocal reads
        reads += 1
        for event in events(path):
            yield event
            raise OSError("local storage unavailable after one event")

    with monkeypatch.context() as patch:
        patch.setattr(cursor, "events", partial)
        with pytest.raises(OSError, match="storage unavailable"):
            cursor.refresh(path)
    cursor.refresh(path)
    assert cursor.jobs[job_id] == JobStore(path).get(job_id)
    assert reads == 2
