"""Tests for the local foreground job queue (WU-009)."""

from __future__ import annotations

import codecs
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from freellmpool import jobs
from freellmpool import recipes as real_recipes
from freellmpool.artifacts import RunRecordStore
from freellmpool.jobs import (
    JOB_EVENT_CANCELLED,
    JOB_EVENT_COMPLETED,
    JOB_EVENT_FAILED,
    JOB_EVENT_QUEUED,
    JOB_EVENT_STARTED,
    JOB_KIND_ASK,
    JOB_KIND_RECIPE,
    JOB_KNOWN_EVENT_TYPES,
    JOB_SCHEMA_VERSION,
    JOB_STATUS_CANCELLED,
    JOB_STATUS_COMPLETED,
    JOB_STATUS_FAILED,
    JOB_STATUS_PENDING,
    JOB_STATUS_RUNNING,
    DuplicateJobError,
    Job,
    JobError,
    JobEvent,
    JobSpec,
    JobStore,
    UnknownJobError,
    default_jobs_path,
    render_jobs,
    render_run_plan,
    render_run_summary,
    run_pending_jobs,
)
from freellmpool.models import Reply


@pytest.fixture(autouse=True)
def _restore_jobs_module():
    """Several tests below replace jobs-module hooks directly; put them back so
    they cannot leak into later tests (other files run recipe jobs for real)."""
    saved = {name: getattr(jobs, name) for name in _JOBS_HOOKS}
    yield
    for name, value in saved.items():
        setattr(jobs, name, value)


_JOBS_HOOKS = ("write_report", "_default_pool_factory", "_import_recipes")

# ---- helpers --------------------------------------------------------


def _fixed_clock() -> Callable[[], datetime]:
    base = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
    ticks = {"n": 0}

    def _clock() -> datetime:
        ticks["n"] += 1
        return base.fromtimestamp(base.timestamp() + ticks["n"], tz=UTC)

    return _clock


def _store(tmp_path: Path) -> JobStore:
    counter = {"n": 0}

    def _id() -> str:
        counter["n"] += 1
        return f"job-{counter['n']:04d}"

    return JobStore(tmp_path / "jobs.jsonl", clock=_fixed_clock(), id_factory=_id)


def _seq_ids(n: int) -> Callable[[], str]:
    counter = {"n": 0}

    def _id() -> str:
        counter["n"] += 1
        return f"job-{counter['n']:04d}"

    # pre-increment so the first id is job-0001; verify by calling once
    for _ in range(n):
        counter["n"] += 1
    counter["n"] = 0
    return _id


@dataclass
class _FakeRecipeRun:
    output: str = "ok"
    provider_id: str | None = "fake"
    model: str | None = "critic"
    prompt: str = "rendered-prompt"

    @property
    def recipe(self):
        return None


def _fake_recipes_module(behaviour: Callable[[Job], _FakeRecipeRun] | None = None) -> Any:
    """Build a stand-in for freellmpool.recipes with the symbols the runner uses."""

    class _StubRecipeModule:
        def get_recipe(self, name: str):
            return _StubRecipe(name)

        def collect_recipe_input(self, recipe, *, prompt, stdin, input_file, path, cwd=None):
            return prompt or "stub-input", path

        def run_recipe(self, pool, recipe, *, input_text, path, **kwargs):
            if behaviour is not None:
                return behaviour(recipe)
            return _FakeRecipeRun(output=f"ran:{recipe.name}:{input_text}")

        def write_recipe_record(self, run, *, store=None, metadata=None):
            s = store or RunRecordStore()
            return s.append_new(
                kind="recipe",
                title=f"recipe {run.output}",
                prompt=run.prompt,
                output=run.output,
                provider_id=run.provider_id,
                model=run.model,
                recipe="pr-review",
            )

    class _StubRecipe:
        def __init__(self, name: str):
            self.name = name
            self.version = "1.0.0"
            self.role = "critic"

    return _StubRecipeModule()


class _FakePool:
    def __init__(self, replies: list[str] | None = None):
        self.replies = replies or ["ok"]
        self.calls: list[dict[str, Any]] = []

    def ask(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, "kwargs": dict(kwargs)})
        text = self.replies.pop(0) if self.replies else "ok"
        return Reply(text=text, provider_id="fake", model="critic", raw={})


def _pool_factory(pool: _FakePool | None = None) -> Callable[[], Any]:
    pool = pool or _FakePool()
    return lambda: pool


# ---- 1. Add / list / run / watch / cancel commands work -------------


def test_cli_jobs_add_list_watch_cancel_run_round_trip(monkeypatch, tmp_path, capsys):
    """`freellmpool jobs add/list/run/watch/cancel` all dispatch via the CLI."""
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    from freellmpool.cli import main

    rc = main(["jobs", "add", "--recipe", "pr-review", "patch text"])
    assert rc == 0
    job_id = capsys.readouterr().out.strip()
    assert job_id

    rc = main(["jobs", "list"])
    out = capsys.readouterr().out
    assert rc == 0
    assert job_id in out
    assert "pending" in out

    rc = main(["jobs", "watch"])
    out = capsys.readouterr().out
    assert rc == 0
    assert job_id in out

    # Cancel a fresh job and verify the tombstone appears
    rc = main(["jobs", "add", "--recipe", "pr-review", "another"])
    other_id = capsys.readouterr().out.strip()
    rc = main(["jobs", "cancel", other_id])
    out = capsys.readouterr().out
    assert rc == 0
    assert "cancelled" in out

    # Run the first one (which is still pending); needs a fake pool/recipes
    pool = _FakePool()
    import freellmpool.jobs as jobs_mod
    import freellmpool.recipes as recipes_mod

    monkeypatch.setattr(jobs_mod, "_default_pool_factory", lambda _m: (lambda: pool))
    monkeypatch.setattr(jobs_mod, "_import_recipes", lambda: recipes_mod)
    monkeypatch.setattr(jobs_mod, "write_report", lambda *a, **k: Path("/dev/null"))

    rc = main(["jobs", "run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "completed: 1" in out


# ---- 2. Append-only JSONL events with schema 1.0.0 -----------------


def test_jobs_jsonl_events_have_required_fields(tmp_path):
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["schema_version"] == JOB_SCHEMA_VERSION == "1.0.0"
    assert payload["event"] == JOB_EVENT_QUEUED
    assert payload["status"] == JOB_STATUS_PENDING
    assert payload["job_id"] == job.job_id
    assert payload["created_at"].endswith("Z")
    assert payload["spec"]["recipe"] == "pr-review"
    assert payload["spec"]["prompt"] == "x"
    assert payload["attempt"] == 0
    assert payload["seq"] == 1


def test_jobs_event_rejects_wrong_schema(tmp_path):
    path = tmp_path / "jobs.jsonl"
    path.write_text(
        json.dumps({"schema_version": "0.0.9", "event": "queued", "job_id": "x"}) + "\n",
        encoding="utf-8",
    )
    store = JobStore(path)
    assert store.events() == []
    assert store.jobs() == []


# ---- 3. Cancellation is a new event, not a mutation -----------------


def test_cancel_appends_new_tombstone_and_preserves_earlier_events(tmp_path):
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    store.cancel(job.job_id)

    raw_lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 2
    queued = json.loads(raw_lines[0])
    cancelled = json.loads(raw_lines[1])
    assert queued["status"] == JOB_STATUS_PENDING
    assert cancelled["event"] == JOB_EVENT_CANCELLED
    assert cancelled["status"] == JOB_STATUS_CANCELLED
    # The original queued record was not mutated.
    assert queued["status"] == JOB_STATUS_PENDING
    assert queued["seq"] < cancelled["seq"]


def test_cancel_of_unknown_job_raises(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(UnknownJobError):
        store.cancel("job-missing")


def test_cancel_is_idempotent(tmp_path):
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    store.cancel(job.job_id)
    again = store.cancel(job.job_id)
    assert again.status == JOB_STATUS_CANCELLED
    # Only the first cancel appended a tombstone; the second was a no-op.
    raw_lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 2


# ---- 4. Watch renders state without a daemon ------------------------


def test_watch_uses_replayed_state_only(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    # Stale JSONL state from a previous process must show up without any
    # daemon, socket, or external process holding the lock.
    other_store = _store(tmp_path)
    other_store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    # open a new store fresh, no daemon running
    from freellmpool.cli import main

    assert main(["jobs", "watch"]) == 0
    out = capsys.readouterr().out
    assert "pr-review" in out
    assert "pending" in out


# ---- 5. Queue survives process restart by replaying JSONL ----------


def test_queue_state_survives_process_restart(tmp_path):
    first = _store(tmp_path)
    job_a = first.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "a"},
        )
    )
    job_b = first.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "b"},
        )
    )

    # New process: fresh store instance pointing at the same file.
    second = JobStore(tmp_path / "jobs.jsonl")
    replayed = {job.job_id: job for job in second.jobs()}

    assert set(replayed) == {job_a.job_id, job_b.job_id}
    assert replayed[job_a.job_id].status == JOB_STATUS_PENDING
    assert replayed[job_b.job_id].status == JOB_STATUS_PENDING


# ---- 6. Cancelled jobs stay cancelled after replay ------------------


def test_cancelled_jobs_remain_cancelled_after_replay(tmp_path):
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    store.cancel(job.job_id)

    reopened = JobStore(tmp_path / "jobs.jsonl")
    replayed = reopened.get(job.job_id)
    assert replayed is not None
    assert replayed.status == JOB_STATUS_CANCELLED
    assert replayed.is_terminal is True
    assert any(event.event == JOB_EVENT_CANCELLED for event in replayed.events)


# ---- 7. Duplicates create distinct jobs by default ------------------


def test_duplicate_submissions_are_distinct_without_dedupe(tmp_path):
    store = _store(tmp_path)
    first = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "patch"},
        )
    )
    second = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "patch"},
        )
    )
    third = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "patch"},
        )
    )

    ids = {first.job_id, second.job_id, third.job_id}
    assert len(ids) == 3
    assert store.pending().__len__() == 3


def test_optional_dedupe_key_rejects_repeat(tmp_path):
    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review"},
            dedupe_key="pr-review",
        )
    )
    with pytest.raises(DuplicateJobError):
        store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review"},
                dedupe_key="pr-review",
            )
        )


# ---- 8. Failed jobs preserve errors and don't block others ---------


def test_failed_jobs_preserve_error_and_do_not_block_others(tmp_path):
    pool = _FakePool(["ok"])  # always returns ok when called
    recipes = _fake_recipes_module(
        behaviour=lambda recipe: _FakeRecipeRun(output=f"ran:{recipe.name}")
    )

    def boom_recipe(_pool, recipe, *, input_text, path, **kwargs):
        if recipe.name == "bad":
            raise RuntimeError("provider exploded")
        return _FakeRecipeRun(output=f"ok:{recipe.name}:{input_text}")

    recipes.run_recipe = boom_recipe  # type: ignore[assignment]
    recipes.write_recipe_record = lambda run, *, store=None, metadata=None: store.append_new(  # type: ignore[assignment]
        kind="recipe", title="t", prompt=run.prompt, output=run.output, recipe="pr-review"
    )

    # No recipes module report path actually executes here; bypass it.
    import freellmpool.jobs as jobs_mod

    write_report_calls: list[str] = []

    def _fake_write_report(record, fmt, *, store):
        write_report_calls.append(record.run_id)
        return Path("/dev/null")

    jobs_mod.write_report = _fake_write_report

    store = _store(tmp_path)
    job_a = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "good", "prompt": "a"},
        )
    )
    job_b = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "bad", "prompt": "b"},
        )
    )
    job_c = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "good", "prompt": "c"},
        )
    )

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
    )

    a_after = store.get(job_a.job_id)
    b_after = store.get(job_b.job_id)
    c_after = store.get(job_c.job_id)
    assert a_after is not None and a_after.status == JOB_STATUS_COMPLETED
    assert b_after is not None and b_after.status == JOB_STATUS_FAILED
    assert c_after is not None and c_after.status == JOB_STATUS_COMPLETED
    assert b_after.last_error and "provider exploded" in b_after.last_error

    assert {job.job_id for job in outcome.completed} == {job_a.job_id, job_c.job_id}
    assert {job.job_id for job in outcome.failed} == {job_b.job_id}

    # JSONL preserves the original queued events intact and appends new ones.
    raw = store.path.read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in raw]
    assert [row["event"] for row in parsed] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_QUEUED,
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,  # job_a
        JOB_EVENT_STARTED,
        JOB_EVENT_FAILED,     # job_b (error preserved)
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,  # job_c
    ]
    failed_event = next(row for row in parsed if row["event"] == JOB_EVENT_FAILED)
    assert "provider exploded" in failed_event["error"]


# ---- 9. --dry-run prints order without mutating ---------------------


def test_dry_run_prints_plan_and_mutates_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "a"},
        )
    )
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "b"},
        )
    )

    from freellmpool.cli import main

    assert main(["jobs", "run", "--dry-run"]) == 0
    plan = capsys.readouterr().out
    assert "Execution plan" in plan
    assert "pr-review" in plan

    after = store.path.read_text(encoding="utf-8").splitlines()
    assert len(after) == 2, f"dry-run must not append events; got {after!r}"


def test_run_plan_renderer_includes_pending_jobs(tmp_path):
    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    output = render_run_plan(store.pending())
    assert "job-" in output
    assert "recipe:pr-review" in output


# ---- 10. --max-failures halts after N consecutive failures ---------


def test_max_failures_halts_after_n_consecutive(tmp_path):
    pool = _FakePool(["ok"])

    def always_fail(_pool, recipe, *, input_text, path, **kwargs):
        raise RuntimeError("nope")

    recipes = _fake_recipes_module()
    recipes.run_recipe = always_fail  # type: ignore[assignment]
    recipes.write_recipe_record = lambda run, *, store=None, metadata=None: store.append_new(  # type: ignore[assignment]
        kind="recipe", title="t", prompt=run.prompt, output="unused", recipe="pr-review"
    )

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = _store(tmp_path)
    pending_ids = [
        store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review", "prompt": str(i)},
            )
        ).job_id
        for i in range(5)
    ]

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
        max_failures=2,
    )

    assert outcome.halted_by_max_failures is True
    assert outcome.consecutive_failures == 2
    assert len(outcome.failed) == 2
    # The remaining pending jobs are left intact and unrelated to the halt.
    remaining_pending = {job.job_id for job in store.pending()}
    assert remaining_pending == set(pending_ids[2:])

    # The runner did not corrupt unrelated queued records: their queued
    # events still appear at the top of the JSONL untouched.
    parsed = [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()]
    queued_records = [row for row in parsed if row["event"] == JOB_EVENT_QUEUED]
    assert len(queued_records) == 5
    for record in queued_records:
        assert record["status"] == JOB_STATUS_PENDING


def test_max_failures_one_aborts_immediately(tmp_path):
    pool = _FakePool(["ok"])

    def always_fail(_pool, recipe, *, input_text, path, **kwargs):
        raise RuntimeError("nope")

    recipes = _fake_recipes_module()
    recipes.run_recipe = always_fail  # type: ignore[assignment]
    recipes.write_recipe_record = lambda run, *, store=None, metadata=None: store.append_new(  # type: ignore[assignment]
        kind="recipe", title="t", prompt=run.prompt, output="unused", recipe="pr-review"
    )

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = _store(tmp_path)
    for i in range(3):
        store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review", "prompt": str(i)},
            )
        )

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
        max_failures=1,
    )
    assert outcome.halted_by_max_failures is True
    assert outcome.consecutive_failures == 1
    assert len(outcome.failed) == 1
    assert store.pending().__len__() == 2


def test_max_failures_resets_after_success(tmp_path):
    pool = _FakePool(["ok"])

    fail_count = {"n": 0}

    def maybe_fail(_pool, recipe, *, input_text, path, **kwargs):
        fail_count["n"] += 1
        if fail_count["n"] == 1:
            raise RuntimeError("first")
        return _FakeRecipeRun(output="ok")

    recipes = _fake_recipes_module()
    recipes.run_recipe = maybe_fail  # type: ignore[assignment]
    recipes.write_recipe_record = lambda run, *, store=None, metadata=None: store.append_new(  # type: ignore[assignment]
        kind="recipe", title="t", prompt=run.prompt, output=run.output, recipe="pr-review"
    )

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = _store(tmp_path)
    for i in range(3):
        store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review", "prompt": str(i)},
            )
        )

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
        max_failures=2,
    )
    # 1 failure, 1 success (resets), 1 failure, 1 success -> not halted.
    assert outcome.halted_by_max_failures is False
    assert outcome.consecutive_failures == 0
    assert len(outcome.completed) == 2
    assert len(outcome.failed) == 1


# ---- 11. Reports written via WU-008 helpers ------------------------


def test_completed_recipe_jobs_write_reports_via_wu008(tmp_path):
    pool = _FakePool(["ok"])
    recipes = _fake_recipes_module()

    record_store = RunRecordStore(
        tmp_path / "records.jsonl",
        reports_dir=tmp_path / "reports",
        clock=_fixed_clock(),
    )

    captured_reports: list[tuple[str, str]] = []

    def _spy_write_report(record, fmt, *, store):
        captured_reports.append((record.run_id, fmt))
        path = record_store.report_path(record.run_id, fmt)
        # Actually write the report so callers can rely on the WU-008 side effect.
        from freellmpool.reports import render_markdown_report

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_markdown_report(record), encoding="utf-8")
        return path

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = _spy_write_report

    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
        record_store=record_store,
    )

    assert len(outcome.completed) == 1
    assert len(captured_reports) == 1
    run_id, fmt = captured_reports[0]
    assert fmt == "md"
    # The WU-008 helper wrote the markdown report to the deterministic path.
    md_path = record_store.report_path(run_id, "md")
    assert md_path.exists()
    body = md_path.read_text(encoding="utf-8")
    assert run_id in body
    # The job event records the run_id of the produced report.
    completed_event = next(
        event for event in store.events() if event.event == JOB_EVENT_COMPLETED
    )
    assert completed_event.run_id == run_id


# ---- 12. Default path and env override ------------------------------


def test_default_jobs_path_uses_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "override.jsonl"))
    assert default_jobs_path() == tmp_path / "override.jsonl"


def test_default_jobs_path_falls_back_to_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("FREELLMPOOL_JOBS_PATH", raising=False)
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path / "data"))
    assert default_jobs_path() == tmp_path / "data" / "jobs.jsonl"


def test_store_creates_parent_dir(tmp_path):
    nested = tmp_path / "deep" / "jobs.jsonl"
    store = JobStore(nested)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    assert nested.exists()


# ---- Ask-job path --------------------------------------------------


def test_ask_job_records_completion_and_output(tmp_path):
    pool = _FakePool(["hello world"])
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_ASK,
            payload={
                "kind": "ask",
                "role": "summarizer",
                "prompt": "summarize this",
                "max_tokens": 128,
                "timeout": 5.0,
            },
        )
    )

    outcome = run_pending_jobs(store, pool_factory=_pool_factory(pool))
    assert len(outcome.completed) == 1
    after = store.get(job.job_id)
    assert after is not None and after.status == JOB_STATUS_COMPLETED
    assert after.output == "hello world"
    # The pool received our prompt + role system prefix.
    assert pool.calls and "summarize this" in pool.calls[0]["prompt"]
    assert "summarize" in pool.calls[0]["kwargs"]["system"].lower()


def test_ask_job_failure_path_records_error(tmp_path):
    class BoomPool(_FakePool):
        def ask(self, prompt, **kwargs):
            raise RuntimeError("provider down")

    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_ASK,
            payload={"kind": "ask", "role": None, "prompt": "x"},
        )
    )
    outcome = run_pending_jobs(store, pool_factory=_pool_factory(BoomPool()))
    assert len(outcome.failed) == 1
    after = store.get(job.job_id)
    assert after is not None
    assert after.status == JOB_STATUS_FAILED
    assert after.last_error and "provider down" in after.last_error


# ---- Renderers ------------------------------------------------------


def test_render_jobs_includes_status_and_label(tmp_path):
    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    text = render_jobs(store.jobs())
    assert "job id" in text
    assert "pending" in text
    assert "recipe:pr-review" in text


def test_render_run_summary_includes_halt_flag():
    outcome = jobs.RunOutcome(
        completed=(),
        failed=(),
        cancelled=(),
        pending=(),
        consecutive_failures=3,
        halted_by_max_failures=True,
    )
    text = render_run_summary(outcome)
    assert "halted" in text


def test_event_serialization_round_trips():
    event = JobEvent(
        seq=7,
        event=JOB_EVENT_QUEUED,
        job_id="job-xyz",
        created_at="2026-06-19T12:00:00Z",
        status=JOB_STATUS_PENDING,
        spec={"kind": "recipe", "recipe": "pr-review"},
        attempt=0,
        attempt_metadata={"number": 0},
    )
    data = event.to_dict()
    assert data["schema_version"] == JOB_SCHEMA_VERSION
    again = JobEvent.from_dict(data)
    assert again == event


def test_run_outcome_total_processed_counts_completed_and_failed():
    outcome = jobs.RunOutcome(
        completed=("a", "b"),
        failed=("c",),
        cancelled=(),
        pending=("d",),
        consecutive_failures=0,
        halted_by_max_failures=False,
    )
    assert outcome.total_processed == 3
    assert outcome.had_failures is True


# ---- CLI behavior edge cases ----------------------------------------


def test_cli_jobs_add_without_recipe_or_role_errors(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    from freellmpool.cli import main

    rc = main(["jobs", "add"])
    assert rc == 2
    assert "recipe" in capsys.readouterr().err or "role" in capsys.readouterr().err


def test_cli_jobs_add_role_requires_prompt(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    from freellmpool.cli import main

    rc = main(["jobs", "add", "--role", "summarizer"])
    assert rc == 2
    assert "prompt" in capsys.readouterr().err


def test_cli_jobs_add_ask_job_uses_pool_ask(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    pool = _FakePool(["answer"])
    import freellmpool.jobs as jobs_mod

    jobs_mod._default_pool_factory = lambda _m: (lambda: pool)

    from freellmpool.cli import main

    rc = main(["jobs", "add", "--role", "summarizer", "hi"])
    assert rc == 0
    job_id = capsys.readouterr().out.strip()

    rc = main(["jobs", "run"])
    assert rc == 0

    after = JobStore(tmp_path / "jobs.jsonl").get(job_id)
    assert after is not None and after.status == JOB_STATUS_COMPLETED
    assert after.output == "answer"


def test_cli_jobs_run_returns_5_when_halted_by_max_failures(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    pool = _FakePool(["ok"])

    def always_fail(_pool, recipe, *, input_text, path, **kwargs):
        raise RuntimeError("nope")

    recipes = _fake_recipes_module()
    recipes.run_recipe = always_fail  # type: ignore[assignment]
    recipes.write_recipe_record = lambda run, *, store=None, metadata=None: store.append_new(  # type: ignore[assignment]
        kind="recipe", title="t", prompt=run.prompt, output="unused", recipe="pr-review"
    )

    import freellmpool.jobs as jobs_mod

    jobs_mod._default_pool_factory = lambda _m: (lambda: pool)
    jobs_mod._import_recipes = lambda: recipes
    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = JobStore(tmp_path / "jobs.jsonl", id_factory=_seq_ids(0))
    counter = {"n": 0}

    def _id() -> str:
        counter["n"] += 1
        return f"job-{counter['n']:04d}"

    store = JobStore(tmp_path / "jobs.jsonl", id_factory=_id)
    for i in range(2):
        store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review", "prompt": str(i)},
            )
        )

    from freellmpool.cli import main

    rc = main(["jobs", "run", "--max-failures", "1"])
    assert rc == 5
    out = capsys.readouterr().out
    assert "halted" in out


# ---- WU-009 edge cases ---------------------------------------------
#
# The five tests below cover the explicit edge cases the orchestrator
# flagged as missing. Each test asserts the *contract*, not the
# implementation detail, so they remain valid even if the runner is
# refactored as long as the externally observable behaviour holds.


def test_job_event_to_dict_emits_id_and_attempt_metadata():
    """``to_dict`` writes both top-level ``id`` and ``job_id``, plus
    ``attempt_metadata`` carrying the attempt number.

    The WU-009 contract is that future readers should be able to address
    an event via either a stable ``id`` alias or the legacy ``job_id``
    field. ``attempt_metadata`` is the expansion point for richer
    per-attempt data (resumed, previous_event_seq, …) and the integer
    ``attempt`` must always be mirrored under ``attempt_metadata.number``
    so the two never drift on append.
    """
    event = JobEvent(
        seq=3,
        event=JOB_EVENT_STARTED,
        job_id="job-xyz",
        created_at="2026-06-19T12:00:03Z",
        status=JOB_STATUS_RUNNING,
        spec={"kind": "recipe", "recipe": "pr-review"},
        attempt=2,
        attempt_metadata={"number": 2, "resumed": True},
    )

    payload = event.to_dict()

    assert payload["id"] == "job-xyz"
    assert payload["job_id"] == "job-xyz"
    assert payload["id"] == payload["job_id"]
    assert payload["attempt"] == 2
    assert payload["attempt_metadata"]["number"] == 2
    assert payload["attempt_metadata"]["resumed"] is True


def test_job_event_from_dict_accepts_top_level_id_without_job_id():
    """``from_dict`` must accept events that carry only top-level ``id``.

    Older log writers (and external tools that synthesise events by
    hand) may emit only ``id`` and omit the legacy ``job_id`` alias. The
    replay path should treat ``id`` and ``job_id`` as equivalent and
    succeed without raising ``JobError``.
    """
    payload = {
        "schema_version": JOB_SCHEMA_VERSION,
        "seq": 1,
        "event": JOB_EVENT_QUEUED,
        "id": "job-legacy",
        # NOTE: no "job_id" key on purpose
        "created_at": "2026-06-19T12:00:00Z",
        "status": JOB_STATUS_PENDING,
        "spec": {"kind": "recipe", "recipe": "pr-review"},
        "attempt": 0,
        "attempt_metadata": {"number": 0},
    }

    event = JobEvent.from_dict(payload)

    assert event.job_id == "job-legacy"
    assert event.seq == 1
    assert event.event == JOB_EVENT_QUEUED
    assert event.attempt == 0
    assert event.attempt_metadata["number"] == 0


def test_job_store_iteration_is_fifo_not_lexicographic(tmp_path):
    """``jobs()`` and ``pending()`` order by append sequence, not job_id.

    Use an ``id_factory`` that returns deliberately non-sorted ids
    (``job-z``, ``job-a``, ``job-m``). If the ordering fell back to a
    lexicographic sort on ``job_id`` the result would be
    ``job-a, job-m, job-z``; the FIFO contract demands the original
    append order ``job-z, job-a, job-m``.
    """
    sequence = iter(["job-z", "job-a", "job-m"])

    def _id_factory() -> str:
        return next(sequence)

    store = JobStore(tmp_path / "jobs.jsonl", id_factory=_id_factory)

    added_ids: list[str] = []
    for recipe in ("one", "two", "three"):
        added = store.add(
            JobSpec(
                kind=JOB_KIND_RECIPE,
                payload={"kind": "recipe", "recipe": "pr-review", "prompt": recipe},
            )
        )
        added_ids.append(added.job_id)

    assert added_ids == ["job-z", "job-a", "job-m"]

    observed = [job.job_id for job in store.jobs()]
    assert observed == ["job-z", "job-a", "job-m"], (
        "jobs() must iterate in FIFO append order, not by job_id"
    )

    pending_ids = [job.job_id for job in store.pending()]
    assert pending_ids == ["job-z", "job-a", "job-m"], (
        "pending() must iterate in FIFO append order, not by job_id"
    )


def test_cli_jobs_run_dry_run_with_limit_one_prints_only_first_job(monkeypatch, tmp_path):
    """``freellmpool jobs run --dry-run --limit 1`` prints only the first
    job in FIFO order and leaves the JSONL queue file unchanged.

    This pins the dry-run + limit interaction end-to-end through the
    real CLI entry point. The ``--limit 1`` slice must come from the
    same FIFO snapshot ``run_pending_jobs`` would consume, and the
    queue file bytes must be identical before and after the invocation.
    """
    import contextlib
    import io

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    # Deliberately non-sorted ids so a lexicographic sort would
    # shuffle the order; FIFO should still produce ``job-z`` first.
    ids = iter(["job-z", "job-a", "job-m"])
    store = JobStore(
        tmp_path / "jobs.jsonl",
        clock=_fixed_clock(),
        id_factory=lambda: next(ids),
    )
    added: list[str] = []
    for prompt in ("alpha", "beta", "gamma"):
        added.append(
            store.add(
                JobSpec(
                    kind=JOB_KIND_RECIPE,
                    payload={
                        "kind": "recipe",
                        "recipe": "pr-review",
                        "prompt": prompt,
                    },
                )
            ).job_id
        )
    assert added == ["job-z", "job-a", "job-m"]

    path = store.path
    before_bytes = path.read_bytes()
    assert len(before_bytes.splitlines()) == 3

    from freellmpool.cli import main

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(["jobs", "run", "--dry-run", "--limit", "1"])
    assert rc == 0
    output = buf.getvalue()

    # The first FIFO job is the only one rendered in the dry-run
    # plan. The remaining two jobs must NOT appear in the output.
    assert added[0] in output
    assert added[1] not in output
    assert added[2] not in output
    assert "Execution plan" in output

    after_bytes = path.read_bytes()
    assert after_bytes == before_bytes, (
        "dry-run must not append events to the queue file"
    )


def test_cli_jobs_run_dry_run_rejects_invalid_max_failures(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    from freellmpool.cli import main

    for bad in ("0", "-1"):
        capsys.readouterr()
        assert main(["jobs", "run", "--dry-run", "--max-failures", bad]) == 3
        assert "--max-failures" in capsys.readouterr().err


def test_stranded_started_job_is_resumed_and_completed(tmp_path):
    """A queue with ``queued`` + ``started`` but no terminal event must be
    retryable after replay.

    Simulate a previous ``freellmpool jobs run`` that crashed after
    appending ``started`` but before appending ``completed``/``failed``.
    The next ``run_pending_jobs`` invocation must:

      1. pick the stranded job up in ``pending()``,
      2. append a *new* ``started`` event with ``attempt + 1`` and a
         ``resumed: True`` marker in ``attempt_metadata``, and
      3. append a terminal ``completed`` (or ``failed``) event so the
         job leaves the non-terminal state.

    The original ``queued`` and ``started`` events must remain in the
    JSONL untouched — replay safety depends on it.
    """
    path = tmp_path / "jobs.jsonl"
    # Pre-seed the JSONL with a queued event and a stranded started
    # event from a crashed previous run. seq 1 = queued (attempt 0),
    # seq 2 = started (attempt 1) without a terminal follow-up.
    queued = {
        "schema_version": JOB_SCHEMA_VERSION,
        "seq": 1,
        "event": JOB_EVENT_QUEUED,
        "id": "job-stranded",
        "job_id": "job-stranded",
        "created_at": "2026-06-19T12:00:00Z",
        "status": JOB_STATUS_PENDING,
        "spec": {"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        "attempt": 0,
        "attempt_metadata": {"number": 0},
    }
    started = {
        "schema_version": JOB_SCHEMA_VERSION,
        "seq": 2,
        "event": JOB_EVENT_STARTED,
        "id": "job-stranded",
        "job_id": "job-stranded",
        "created_at": "2026-06-19T12:00:01Z",
        "status": JOB_STATUS_RUNNING,
        "spec": {"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        "attempt": 1,
        "attempt_metadata": {"number": 1},
    }
    path.write_text(
        json.dumps(queued) + "\n" + json.dumps(started) + "\n", encoding="utf-8"
    )

    # Stand-in pool + recipes module so the runner can complete the job.
    pool = _FakePool(["ok"])
    recipes = _fake_recipes_module()

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = JobStore(path, clock=_fixed_clock())
    # Sanity: the stranded job is non-terminal and therefore retryable.
    assert store.pending()
    assert store.pending()[0].status == "running"

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
    )

    assert len(outcome.completed) == 1
    after = store.get("job-stranded")
    assert after is not None
    assert after.status == JOB_STATUS_COMPLETED
    # The run incremented the attempt counter above the stranded value.
    assert after.attempt == 2

    # The JSONL preserved the original queued + started events and
    # appended two new events: a fresh started (resumed) and a completed.
    parsed = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events = [row["event"] for row in parsed]
    assert events == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_STARTED,  # resumed
        JOB_EVENT_COMPLETED,
    ]
    # The resumed started event must carry attempt 2 and the resumed
    # marker so operators can grep for crash recoveries.
    resumed_event = parsed[2]
    assert resumed_event["event"] == JOB_EVENT_STARTED
    assert resumed_event["attempt"] == 2
    assert resumed_event["attempt_metadata"]["number"] == 2
    assert resumed_event["attempt_metadata"].get("resumed") is True


# ---- WU-009 unknown future event replay -----------------------------
#
# A future version of the queue may emit event types this implementation
# does not know about. The contract is that ``JobEvent.from_dict`` must
# reject unknown types (raising ``JobError``) and that
# ``_read_jsonl_events`` must continue skipping those lines so they
# cannot mutate the materialized view of an already-terminal job.


def _write_event(
    path: Path,
    *,
    seq: int,
    event: str,
    job_id: str,
    status: str,
    created_at: str,
    attempt: int = 0,
    spec: dict[str, Any] | None = None,
    **extra: Any,
) -> None:
    """Append a single schema 1.0.0 JSONL event line to ``path``."""
    payload = {
        "schema_version": JOB_SCHEMA_VERSION,
        "seq": seq,
        "event": event,
        "id": job_id,
        "job_id": job_id,
        "created_at": created_at,
        "status": status,
        "spec": spec or {"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        "attempt": attempt,
        "attempt_metadata": {"number": attempt},
    }
    payload.update(extra)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload) + "\n")


def test_unknown_future_event_after_cancelled_does_not_resurrect_job(tmp_path):
    """A JSONL containing queued → cancelled → unknown future event for the
    same id must replay as ``cancelled``.

    The unknown future event carries ``status=running`` and the same
    ``job_id`` as the already-cancelled job. Without the unknown-event
    rejection the replay path would apply it and the materialized job
    would flip back to ``running``, resurrecting a terminal job. With the
    rejection in place, ``_read_jsonl_events`` silently drops the unknown
    line and the job stays terminal.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-future",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_CANCELLED,
        job_id="job-future",
        status=JOB_STATUS_CANCELLED,
        created_at="2026-06-19T12:00:01Z",
    )
    # Future event type this implementation does not know about. If it
    # were applied, the job would flip to ``running``.
    _write_event(
        path,
        seq=3,
        event="resumed-by-future-writer",
        job_id="job-future",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:02Z",
        attempt=2,
    )

    store = JobStore(path, clock=_fixed_clock())

    replayed = store.get("job-future")
    assert replayed is not None
    # Materialized status must still be cancelled — the unknown event did
    # not resurrect the job.
    assert replayed.status == JOB_STATUS_CANCELLED
    assert replayed.is_terminal is True
    # The materialized events tuple only carries the two known events;
    # the unknown future event is dropped.
    observed_events = [ev.event for ev in replayed.events]
    assert observed_events == [JOB_EVENT_QUEUED, JOB_EVENT_CANCELLED]
    # The job is no longer pending and therefore not retryable.
    assert store.pending() == []
    # ``store.jobs()`` still returns the job in FIFO order with the
    # terminal status preserved.
    assert [job.status for job in store.jobs()] == [JOB_STATUS_CANCELLED]


def test_unknown_event_is_skipped_from_materialized_events(tmp_path):
    """An unknown event line must not appear in ``store.events()``.

    The skipped line must not affect FIFO ordering, status, attempt
    counter, attempt_metadata, or retryability of any job in the log.
    """
    path = tmp_path / "jobs.jsonl"
    # Job A: queued → cancelled (terminal), then an unknown event in
    # between the two normal events to confirm the unknown line is
    # silently dropped mid-log without breaking the replay.
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-a",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
    )
    _write_event(
        path,
        seq=2,
        event="future-only-state",
        job_id="job-a",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:01Z",
        attempt=1,
    )
    _write_event(
        path,
        seq=3,
        event=JOB_EVENT_CANCELLED,
        job_id="job-a",
        status=JOB_STATUS_CANCELLED,
        created_at="2026-06-19T12:00:02Z",
    )
    # Job B: a separate job with an unknown event appended at the end.
    _write_event(
        path,
        seq=4,
        event=JOB_EVENT_QUEUED,
        job_id="job-b",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:03Z",
    )
    _write_event(
        path,
        seq=5,
        event="checkpoint-future",
        job_id="job-b",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:04Z",
        attempt=2,
    )

    store = JobStore(path, clock=_fixed_clock())

    # The materialized events list contains no unknown event types.
    materialized_event_types = [ev.event for ev in store.events()]
    assert materialized_event_types == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_CANCELLED,
        JOB_EVENT_QUEUED,
    ]
    # Job A: cancelled, no unknown event affected its attempt/status.
    job_a = store.get("job-a")
    assert job_a is not None
    assert job_a.status == JOB_STATUS_CANCELLED
    assert job_a.attempt == 0
    assert job_a.attempt_metadata.get("number") == 0
    # Job B: still pending (queued) because the unknown event with
    # status=running was skipped; its attempt counter is unchanged.
    job_b = store.get("job-b")
    assert job_b is not None
    assert job_b.status == JOB_STATUS_PENDING
    assert job_b.attempt == 0
    # FIFO order preserved: job-a before job-b.
    assert [job.job_id for job in store.jobs()] == ["job-a", "job-b"]
    # Only job-b is retryable.
    pending_ids = [job.job_id for job in store.pending()]
    assert pending_ids == ["job-b"]


def test_malformed_trailing_line_remains_non_fatal(tmp_path):
    """A malformed trailing JSONL line must not abort replay.

    The contract is that ``_read_jsonl_events`` silently skips lines
    that fail ``json.loads`` (existing behaviour) and lines that raise
    ``JobError`` during ``JobEvent.from_dict`` (now also true for
    unknown event types). The store must continue past such lines and
    expose only the well-formed events.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-good-1",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_CANCELLED,
        job_id="job-good-1",
        status=JOB_STATUS_CANCELLED,
        created_at="2026-06-19T12:00:01Z",
    )
    # Trailing garbage: not JSON.
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
        fh.write("\n")
        # Unknown event type — a fresh ``JobError`` path.
        fh.write(
            json.dumps(
                {
                    "schema_version": JOB_SCHEMA_VERSION,
                    "seq": 3,
                    "event": "resumed-by-future-writer",
                    "id": "job-good-1",
                    "job_id": "job-good-1",
                    "created_at": "2026-06-19T12:00:02Z",
                    "status": JOB_STATUS_RUNNING,
                    "spec": {},
                    "attempt": 3,
                    "attempt_metadata": {"number": 3},
                }
            )
            + "\n"
        )
        # Another well-formed event after the trailing garbage so the
        # store does not stop scanning on first error.
        fh.write(
            json.dumps(
                {
                    "schema_version": JOB_SCHEMA_VERSION,
                    "seq": 4,
                    "event": JOB_EVENT_QUEUED,
                    "id": "job-good-2",
                    "job_id": "job-good-2",
                    "created_at": "2026-06-19T12:00:03Z",
                    "status": JOB_STATUS_PENDING,
                    "spec": {"kind": "recipe", "recipe": "pr-review"},
                    "attempt": 0,
                    "attempt_metadata": {"number": 0},
                }
            )
            + "\n"
        )

    store = JobStore(path, clock=_fixed_clock())

    # The store did not abort: both well-formed jobs are visible and
    # job-good-1 is still cancelled (the unknown event did not
    # resurrect it).
    assert [job.job_id for job in store.jobs()] == ["job-good-1", "job-good-2"]
    job_one = store.get("job-good-1")
    assert job_one is not None and job_one.status == JOB_STATUS_CANCELLED
    # No unknown event type leaked into the materialized event stream.
    materialized = [ev.event for ev in store.events()]
    assert "resumed-by-future-writer" not in materialized
    assert materialized == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_CANCELLED,
        JOB_EVENT_QUEUED,
    ]


def test_job_event_from_dict_rejects_unknown_event_type_directly():
    """``JobEvent.from_dict`` must raise ``JobError`` on an unknown event.

    This pins the *direct* rejection (not just the replay-time skip) so
    any caller using ``from_dict`` outside the JSONL path is protected
    from accidentally materialising future event types.
    """
    payload = {
        "schema_version": JOB_SCHEMA_VERSION,
        "seq": 1,
        "event": "future-event-type",
        "id": "job-xyz",
        "job_id": "job-xyz",
        "created_at": "2026-06-19T12:00:00Z",
        "status": JOB_STATUS_RUNNING,
        "spec": {"kind": "recipe", "recipe": "pr-review"},
        "attempt": 1,
        "attempt_metadata": {"number": 1},
    }
    with pytest.raises(JobError) as exc_info:
        JobEvent.from_dict(payload)
    assert "future-event-type" in str(exc_info.value)


def test_known_event_types_constant_is_complete():
    """The ``JOB_KNOWN_EVENT_TYPES`` constant must enumerate every WU-009
    event type this implementation supports.

    This guards against a silent regression where a new event type is
    added (e.g. ``paused``) but the ``JOB_KNOWN_EVENT_TYPES`` constant is
    forgotten, which would silently accept the event for replay while
    leaving the rest of the code unaware of it.
    """
    assert JOB_KNOWN_EVENT_TYPES == frozenset(
        {
            JOB_EVENT_QUEUED,
            JOB_EVENT_STARTED,
            JOB_EVENT_COMPLETED,
            JOB_EVENT_FAILED,
            JOB_EVENT_CANCELLED,
        }
    )


# ---- WU-009 cancellation terminality fixes -------------------------


def test_cancelled_job_rejects_later_completed_on_replay(tmp_path):
    """queued → started → cancelled → completed must replay as cancelled.

    A cancellation tombstone is terminal. Later known events in the append-
    only log must be tolerated but must not resurrect the materialized status,
    attempt metadata, retryability, or terminal state.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-x",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
        attempt=0,
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_STARTED,
        job_id="job-x",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:01Z",
        attempt=1,
    )
    _write_event(
        path,
        seq=3,
        event=JOB_EVENT_CANCELLED,
        job_id="job-x",
        status=JOB_STATUS_CANCELLED,
        created_at="2026-06-19T12:00:02Z",
        attempt=1,
    )
    _write_event(
        path,
        seq=4,
        event=JOB_EVENT_COMPLETED,
        job_id="job-x",
        status=JOB_STATUS_COMPLETED,
        created_at="2026-06-19T12:00:03Z",
        attempt=1,
        spec={"kind": "recipe", "recipe": "pr-review"},
    )

    store = JobStore(path, clock=_fixed_clock())
    replayed = store.get("job-x")
    assert replayed is not None
    assert replayed.status == JOB_STATUS_CANCELLED
    assert replayed.is_terminal is True
    assert replayed.attempt == 1
    assert replayed.attempt_metadata.get("number") == 1
    assert "job-x" not in {job.job_id for job in store.pending()}


def test_cancelled_job_rejects_later_failed_on_replay(tmp_path):
    """queued → started → cancelled → failed must replay as cancelled.

    The later ``failed`` event must not replace the tombstone status and
    its error must not leak into ``last_error``.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-y",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
        attempt=0,
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_STARTED,
        job_id="job-y",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:01Z",
        attempt=1,
    )
    _write_event(
        path,
        seq=3,
        event=JOB_EVENT_CANCELLED,
        job_id="job-y",
        status=JOB_STATUS_CANCELLED,
        created_at="2026-06-19T12:00:02Z",
        attempt=1,
    )
    _write_event(
        path,
        seq=4,
        event=JOB_EVENT_FAILED,
        job_id="job-y",
        status=JOB_STATUS_FAILED,
        created_at="2026-06-19T12:00:03Z",
        attempt=1,
    )

    store = JobStore(path, clock=_fixed_clock())
    replayed = store.get("job-y")
    assert replayed is not None
    assert replayed.status == JOB_STATUS_CANCELLED
    assert replayed.is_terminal is True
    assert replayed.last_error is None
    assert "later failure" not in (replayed.last_error or "")
    assert "job-y" not in {job.job_id for job in store.pending()}


def test_recipe_job_cancelled_during_execution_does_not_complete(tmp_path):
    """If a provider cancels a job after ``started`` is appended, the runner
    must record it as cancelled and must not append ``completed``.
    """
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    class _CancelThenReturnRecipeModule:
        def get_recipe(self, _name):
            return _StubCancelRecipe()

        def collect_recipe_input(self, _recipe, *, prompt, stdin, input_file, path, cwd=None):
            return prompt or "stub-input", path

        def run_recipe(self, _pool, _recipe, *, input_text, path, **kwargs):
            # Simulate a race: cancellation arrives while the provider is
            # busy, after the runner has already appended ``started``.
            store.cancel(job.job_id)
            return _FakeRecipeRun(output="ran-after-cancel")

        def write_recipe_record(self, run, *, store=None, metadata=None):
            s = store or RunRecordStore()
            return s.append_new(
                kind="recipe",
                title="t",
                prompt=run.prompt,
                output=run.output,
                recipe="pr-review",
            )

    class _StubCancelRecipe:
        name = "pr-review"
        version = "1.0.0"
        role = "critic"

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(),
        recipes_module=_CancelThenReturnRecipeModule(),
        record_store=RunRecordStore(tmp_path / "records.jsonl"),
    )

    assert {j.job_id for j in outcome.cancelled} == {job.job_id}
    job_events = [e for e in store.events() if e.job_id == job.job_id]
    assert [e.event for e in job_events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_CANCELLED,
    ]


def test_recipe_job_cancelled_before_exception_does_not_fail(tmp_path):
    """If a provider cancels a job and then raises, the runner must record
    it as cancelled and must not append ``failed``.
    """
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    class _CancelThenRaiseRecipeModule:
        def get_recipe(self, _name):
            return _StubCancelRecipe()

        def collect_recipe_input(self, _recipe, *, prompt, stdin, input_file, path, cwd=None):
            return prompt or "stub-input", path

        def run_recipe(self, _pool, _recipe, *, input_text, path, **kwargs):
            store.cancel(job.job_id)
            raise RuntimeError("provider exploded after cancel")

        def write_recipe_record(self, run, *, store=None, metadata=None):
            s = store or RunRecordStore()
            return s.append_new(
                kind="recipe",
                title="t",
                prompt=run.prompt,
                output=run.output,
                recipe="pr-review",
            )

    class _StubCancelRecipe:
        name = "pr-review"
        version = "1.0.0"
        role = "critic"

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(),
        recipes_module=_CancelThenRaiseRecipeModule(),
        record_store=RunRecordStore(tmp_path / "records.jsonl"),
    )

    assert {j.job_id for j in outcome.cancelled} == {job.job_id}
    assert not outcome.failed
    job_events = [e for e in store.events() if e.job_id == job.job_id]
    assert [e.event for e in job_events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_CANCELLED,
    ]
    after = store.get(job.job_id)
    assert after is not None
    assert after.status == JOB_STATUS_CANCELLED
    assert after.last_error is None


# ---- WU-009 terminal replay freeze for completed/failed ------------


def test_completed_job_rejects_later_started_and_stays_terminal(tmp_path):
    """queued → completed → started must replay as completed.

    A later known event must not overwrite the first terminal status or the
    terminal side effects (output, provider_id, model, run_id, attempt).
    """
    path = tmp_path / "jobs.jsonl"
    spec: dict[str, Any] = {"kind": "recipe", "recipe": "pr-review", "prompt": "x"}
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-complete",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
        attempt=0,
        spec=spec,
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_COMPLETED,
        job_id="job-complete",
        status=JOB_STATUS_COMPLETED,
        created_at="2026-06-19T12:00:01Z",
        attempt=1,
        spec=spec,
        output="final output",
        run_id="run-abc",
        provider_id="openai",
        model="gpt-4",
    )
    _write_event(
        path,
        seq=3,
        event=JOB_EVENT_STARTED,
        job_id="job-complete",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:02Z",
        attempt=2,
        spec=spec,
    )

    store = JobStore(path, clock=_fixed_clock())
    replayed = store.get("job-complete")
    assert replayed is not None
    assert replayed.status == JOB_STATUS_COMPLETED
    assert replayed.is_terminal is True
    assert replayed.output == "final output"
    assert replayed.run_id == "run-abc"
    assert replayed.provider_id == "openai"
    assert replayed.model == "gpt-4"
    assert replayed.attempt == 1
    assert replayed.attempt_metadata.get("number") == 1
    assert "job-complete" not in {job.job_id for job in store.pending()}
    # The later started event is still preserved in event history.
    assert [e.event for e in replayed.events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_COMPLETED,
        JOB_EVENT_STARTED,
    ]


def test_failed_job_rejects_later_started_and_completed(tmp_path):
    """queued → failed → started → completed must replay as failed.

    The first failure error and terminality must be preserved even when
    subsequent known events would otherwise overwrite them.
    """
    path = tmp_path / "jobs.jsonl"
    spec: dict[str, Any] = {"kind": "recipe", "recipe": "pr-review", "prompt": "x"}
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-fail",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
        attempt=0,
        spec=spec,
    )
    _write_event(
        path,
        seq=2,
        event=JOB_EVENT_FAILED,
        job_id="job-fail",
        status=JOB_STATUS_FAILED,
        created_at="2026-06-19T12:00:01Z",
        attempt=1,
        spec=spec,
        error="first failure",
    )
    _write_event(
        path,
        seq=3,
        event=JOB_EVENT_STARTED,
        job_id="job-fail",
        status=JOB_STATUS_RUNNING,
        created_at="2026-06-19T12:00:02Z",
        attempt=2,
        spec=spec,
    )
    _write_event(
        path,
        seq=4,
        event=JOB_EVENT_COMPLETED,
        job_id="job-fail",
        status=JOB_STATUS_COMPLETED,
        created_at="2026-06-19T12:00:03Z",
        attempt=2,
        spec=spec,
        output="later success",
    )

    store = JobStore(path, clock=_fixed_clock())
    replayed = store.get("job-fail")
    assert replayed is not None
    assert replayed.status == JOB_STATUS_FAILED
    assert replayed.is_terminal is True
    assert replayed.last_error == "first failure"
    assert "later success" != replayed.output
    assert replayed.attempt == 1
    assert replayed.attempt_metadata.get("number") == 1
    assert "job-fail" not in {job.job_id for job in store.pending()}
    assert [e.event for e in replayed.events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_FAILED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,
    ]


# ---- WU-009 ask audit metadata -------------------------------------


def test_ask_job_completion_preserves_reply_provider_and_model(tmp_path):
    """An ask-job ``completed`` event must preserve provider_id and model."""
    pool = _FakePool(["hello world"])
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_ASK,
            payload={"kind": "ask", "role": "summarizer", "prompt": "x"},
        )
    )

    outcome = run_pending_jobs(store, pool_factory=_pool_factory(pool))

    assert len(outcome.completed) == 1
    after = store.get(job.job_id)
    assert after is not None
    assert after.status == JOB_STATUS_COMPLETED
    assert after.output == "hello world"
    assert after.provider_id == "fake"
    assert after.model == "critic"

    completed_event = next(
        event
        for event in store.events()
        if event.event == JOB_EVENT_COMPLETED and event.job_id == job.job_id
    )
    assert completed_event.output == "hello world"
    assert completed_event.provider_id == "fake"
    assert completed_event.model == "critic"


def test_ask_job_race_with_terminal_event_does_not_append_second_terminal(tmp_path):
    """If a terminal event appears during ask execution, the runner must not
    append a second terminal event for the same job.
    """
    store = _store(tmp_path)
    job = store.add(
        JobSpec(
            kind=JOB_KIND_ASK,
            payload={"kind": "ask", "role": "summarizer", "prompt": "x"},
        )
    )

    class _RacePool(_FakePool):
        def __init__(self, store: JobStore, job_id: str) -> None:
            super().__init__([])
            self._store = store
            self._job_id = job_id

        def ask(self, prompt, **kwargs):
            # Simulate another runner finishing the job while we are busy.
            spec = self._store.get(self._job_id).spec
            self._store._append_event_locked(
                job_id=self._job_id,
                event_type=JOB_EVENT_COMPLETED,
                status=JOB_STATUS_COMPLETED,
                spec=spec,
                attempt=1,
                attempt_metadata={"number": 1},
                output="race-winner",
                provider_id="race-provider",
                model="race-model",
            )
            return Reply(text="late", provider_id="fake", model="critic", raw={})

    outcome = run_pending_jobs(
        store, pool_factory=_pool_factory(_RacePool(store, job.job_id))
    )

    job_events = [e for e in store.events() if e.job_id == job.job_id]
    assert [e.event for e in job_events] == [
        JOB_EVENT_QUEUED,
        JOB_EVENT_STARTED,
        JOB_EVENT_COMPLETED,
    ]
    final = store.get(job.job_id)
    assert final is not None
    assert final.status == JOB_STATUS_COMPLETED
    # The materialized output is from the first terminal event, not the late reply.
    assert final.output == "race-winner"
    assert final.provider_id == "race-provider"
    assert final.model == "race-model"
    # The runner observed a completion outcome without appending again.
    assert len(outcome.completed) == 1


# ---- WU-009 append after partial trailing JSONL --------------------
#
# Regression coverage for the append-safety contract: if the JSONL ends
# with a malformed partial line that has no trailing newline (e.g. a
# crashed previous writer), the next append must start the new event on
# its own JSONL line so replay can find it. Without the fix the new event
# would be glued to the partial fragment and silently lost on replay.


def test_add_after_partial_trailing_fragment_is_materialised(tmp_path):
    """``store.add`` after a malformed trailing fragment must materialise
    the new job.

    The JSONL is seeded with one well-formed event followed by a partial
    malformed fragment that has no trailing newline. The subsequent
    ``store.add`` call must still return a materialized job visible in
    ``store.jobs()`` / ``store.events()``.
    """
    path = tmp_path / "jobs.jsonl"
    # First well-formed event so the file is not empty when seeded.
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-seed",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
    )
    # Append a partial malformed JSON fragment WITHOUT a trailing newline
    # so the file ends mid-line. The next append must insert a newline
    # before writing the new event.
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json")

    store = JobStore(path, clock=_fixed_clock())
    added = store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )
    assert added.status == JOB_STATUS_PENDING

    # The new job must be visible in jobs()/events().
    job_ids = {job.job_id for job in store.jobs()}
    assert added.job_id in job_ids
    event_job_ids = {event.job_id for event in store.events()}
    assert added.job_id in event_job_ids


def test_add_after_partial_trailing_fragment_separates_jsonl_lines(tmp_path):
    """The new event must land on its own JSONL line after the malformed
    fragment and parse as JSON.

    The raw bytes must contain the original malformed fragment on its own
    line (after the inserted newline) followed by the new event line that
    parses cleanly via ``json.loads``.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-seed",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
    )
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json")

    store = JobStore(path, clock=_fixed_clock())
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
        )
    )

    raw_bytes = path.read_bytes()
    # The malformed fragment is preserved byte-for-byte (append-only) and
    # is now followed by a newline because the writer inserted one before
    # the new event.
    assert b"{not json" in raw_bytes
    assert b"{not json\n" in raw_bytes, (
        "malformed fragment must be left untouched but separated onto its "
        "own line"
    )

    # Splitting on newlines yields the well-formed seed line, the
    # malformed fragment on its own line, and the new valid event line.
    raw_text = raw_bytes.decode("utf-8")
    lines = raw_text.split("\n")
    # Drop the trailing empty string produced by the final newline so we
    # only inspect actual record lines.
    record_lines = [line for line in lines if line != ""]
    assert len(record_lines) == 3, f"expected 3 record lines, got {record_lines!r}"

    malformed_line = record_lines[1]
    assert malformed_line == "{not json", (
        "the malformed fragment must appear unchanged on its own line"
    )

    new_event_line = record_lines[2]
    parsed = json.loads(new_event_line)
    assert parsed["event"] == JOB_EVENT_QUEUED
    assert parsed["status"] == JOB_STATUS_PENDING
    assert parsed["spec"]["recipe"] == "pr-review"


def test_run_after_partial_trailing_fragment_appends_valid_event(tmp_path):
    """A later run/cancel after a partial trailing fragment must append
    a valid event line and replay normally.

    The runner appends ``started`` / ``completed`` events after the
    fragment. Both must land on clean lines and be visible on replay.
    """
    path = tmp_path / "jobs.jsonl"
    _write_event(
        path,
        seq=1,
        event=JOB_EVENT_QUEUED,
        job_id="job-runnable",
        status=JOB_STATUS_PENDING,
        created_at="2026-06-19T12:00:00Z",
        spec={"kind": "recipe", "recipe": "pr-review", "prompt": "x"},
    )
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json")

    pool = _FakePool(["ok"])
    recipes = _fake_recipes_module()

    import freellmpool.jobs as jobs_mod

    jobs_mod.write_report = lambda *a, **k: Path("/dev/null")

    store = JobStore(path, clock=_fixed_clock())
    # Sanity: the well-formed queued event is replayable even with the
    # trailing partial fragment present.
    replayed_before = store.get("job-runnable")
    assert replayed_before is not None
    assert replayed_before.status == JOB_STATUS_PENDING

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        recipes_module=recipes,
    )
    assert len(outcome.completed) == 1

    after = store.get("job-runnable")
    assert after is not None
    assert after.status == JOB_STATUS_COMPLETED

    # Every line in the final file (after splitting on newlines and
    # dropping the trailing empty string) must be either the malformed
    # fragment, or parseable JSON.
    raw_text = path.read_text(encoding="utf-8")
    raw_lines = [line for line in raw_text.split("\n") if line != ""]
    assert len(raw_lines) == 4, f"expected 4 lines, got {raw_lines!r}"
    assert raw_lines[1] == "{not json", (
        "malformed fragment must remain on its own line, unchanged"
    )
    parsed = [json.loads(line) for line in raw_lines if line != "{not json"]
    events = [row["event"] for row in parsed]
    assert events == [JOB_EVENT_QUEUED, JOB_EVENT_STARTED, JOB_EVENT_COMPLETED]


# ---- Relative recipe inputs ------------------------------------------


def test_queued_recipe_reads_relative_inputs_from_where_it_was_queued(tmp_path, monkeypatch):
    """`jobs add --input/--path/--validation-output-file` with relative paths
    must not read another project's files when the queue runs elsewhere."""
    from freellmpool.cli import main

    queued_from, runner_dir = tmp_path / "queued-from", tmp_path / "runner-dir"
    for directory in (queued_from, runner_dir):
        directory.mkdir()
        (directory / "notes.md").write_text(f"notes in {directory.name}", encoding="utf-8")
        (directory / "checks.txt").write_text(f"checks in {directory.name}", encoding="utf-8")
    jobs_path = tmp_path / "jobs.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(jobs_path))
    monkeypatch.chdir(queued_from)
    for argv in (
        ["--recipe", "pr-review", "--input", "notes.md"],
        ["--recipe", "repo-summary", "--path", "*.md"],
        ["--recipe", "metaswarm-worker-review", "summary", "--validation-output-file", "checks.txt"],
    ):
        assert main(["jobs", "add", *argv]) == 0

    monkeypatch.chdir(runner_dir)
    pool = _FakePool(["a", "b", "c"])
    outcome = run_pending_jobs(
        JobStore(jobs_path),
        pool_factory=_pool_factory(pool),
        record_store=RunRecordStore(tmp_path / "runs.jsonl", reports_dir=tmp_path / "reports"),
        recipes_module=real_recipes,
    )

    assert len(outcome.completed) == 3
    prompts = [call["prompt"] for call in pool.calls]
    assert "notes in queued-from" in prompts[0]
    assert "notes in queued-from" in prompts[1]
    assert "checks in queued-from" in prompts[2]
    assert not any("runner-dir" in prompt for prompt in prompts)


def test_recipe_job_queued_without_a_directory_reads_from_the_runner(tmp_path, monkeypatch):
    (tmp_path / "notes.md").write_text("notes in runner", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path)
    store.add(
        JobSpec(
            kind=JOB_KIND_RECIPE,
            payload={"kind": "recipe", "recipe": "pr-review", "input": "notes.md"},
        )
    )
    pool = _FakePool(["a"])

    outcome = run_pending_jobs(
        store,
        pool_factory=_pool_factory(pool),
        record_store=RunRecordStore(tmp_path / "runs.jsonl", reports_dir=tmp_path / "reports"),
        recipes_module=real_recipes,
    )

    assert len(outcome.completed) == 1
    assert "notes in runner" in pool.calls[0]["prompt"]


# ---- Ask-job roles ----------------------------------------------------


def test_queued_ask_job_uses_its_roles_defaults(tmp_path, monkeypatch):
    """A queued `--role` ask gets the role's token budget, routing, temperature
    and task, as `freellmpool ask --role` does; an explicit --max-tokens wins."""
    from freellmpool.cli import main

    jobs_path = tmp_path / "jobs.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(jobs_path))
    assert main(["jobs", "add", "--role", "summarizer", "summarize this"]) == 0
    assert main(["jobs", "add", "--role", "critic", "review this", "--max-tokens", "300"]) == 0
    assert main(["jobs", "add", "--role", "grounded-reader", "read this"]) == 0
    pool = _FakePool(["a", "b", "c"])

    outcome = run_pending_jobs(JobStore(jobs_path), pool_factory=_pool_factory(pool))

    assert len(outcome.completed) == 3
    options = [
        {name: call["kwargs"][name] for name in ("max_tokens", "routing", "temperature", "task")}
        for call in pool.calls
    ]
    assert options == [
        {"max_tokens": 768, "routing": "spread", "temperature": 0.0, "task": None},
        {"max_tokens": 300, "routing": "quality", "temperature": 0.1, "task": None},
        {"max_tokens": 1024, "routing": "quality", "temperature": 0.0, "task": "grounded-reading"},
    ]
    assert "summarize" in pool.calls[0]["kwargs"]["system"].lower()


@pytest.mark.parametrize(
    ("role", "message"),
    [("no-such-role", "unknown role"), ("second-opinion", "--recipe second-opinion")],
)
def test_cli_jobs_add_refuses_roles_an_ask_job_cannot_run(
    tmp_path, monkeypatch, capsys, role, message
):
    from freellmpool.cli import main

    jobs_path = tmp_path / "jobs.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(jobs_path))

    assert main(["jobs", "add", "--role", role, "a prompt"]) == 2

    assert message in capsys.readouterr().err
    assert JobStore(jobs_path).jobs() == []


def test_ask_job_queued_with_an_unknown_role_fails_without_a_call(tmp_path):
    store = _store(tmp_path)
    job = store.add(
        JobSpec(kind=JOB_KIND_ASK, payload={"kind": "ask", "role": "no-such-role", "prompt": "x"})
    )
    pool = _FakePool(["never"])

    outcome = run_pending_jobs(store, pool_factory=_pool_factory(pool))

    assert [failed.job_id for failed in outcome.failed] == [job.job_id]
    assert "unknown role" in (store.get(job.job_id).last_error or "")
    assert pool.calls == []


def test_job_spec_kind_survives_restart_without_redundant_payload_field(tmp_path):
    store = _store(tmp_path)
    payload = {"prompt": "summarize this"}
    created = store.add(JobSpec(kind=JOB_KIND_ASK, payload=payload))
    assert payload == {"prompt": "summarize this"}
    assert created.kind == JOB_KIND_ASK
    restarted = JobStore(store.path)
    assert restarted.get(created.job_id).kind == JOB_KIND_ASK
    fake = _FakePool(["summary"])
    outcome = run_pending_jobs(restarted, pool_factory=_pool_factory(fake))
    assert [job.output for job in outcome.completed] == ["summary"]
    assert [call["prompt"] for call in fake.calls] == ["summarize this"]


def test_job_spec_rejects_contradictory_kinds_before_writing(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(JobError, match="kind"):
        store.add(JobSpec(kind=JOB_KIND_ASK, payload={"kind": JOB_KIND_RECIPE}))
    assert not store.events()


def test_duplicate_generated_job_id_cannot_replace_original_prompt(tmp_path):
    store = JobStore(tmp_path / "jobs.jsonl", id_factory=lambda: "job-fixed")
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    with pytest.raises(DuplicateJobError):
        store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "second"}))
    assert [j.spec["prompt"] for j in store.pending()] == ["first"]
    assert len(store.events()) == 1


@pytest.mark.parametrize("ending", ["", "\r\n"])
@pytest.mark.parametrize(
    "encoding, signature",
    [
        ("utf-16-le", codecs.BOM_UTF16_LE),
        ("utf-16-be", codecs.BOM_UTF16_BE),
        ("utf-32-le", codecs.BOM_UTF32_LE),
        ("utf-32-be", codecs.BOM_UTF32_BE),
    ],
)
def test_restored_journal_does_not_rerun_a_completed_job(tmp_path, encoding, signature, ending):
    store = _store(tmp_path)
    first = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "translated name"}))
    run_pending_jobs(store, pool_factory=_pool_factory(_FakePool(["上野駅 😊"])))
    cancelled = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "cancel"}))
    store.cancel(cancelled.job_id)
    pending = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "remaining"}))

    # An editor saved the lines with a signature and literal Unicode.
    lines = [json.dumps(e.to_dict(), ensure_ascii=False) for e in store.events()]
    raw = signature + ("\r\n".join(lines) + ending).encode(encoding)
    store.path.write_bytes(raw)
    restarted = JobStore(store.path)
    pool = _FakePool()
    result = run_pending_jobs(restarted, pool_factory=_pool_factory(pool))
    assert [call["prompt"] for call in pool.calls] == ["remaining"]
    assert [job.job_id for job in result.completed] == [pending.job_id]
    assert restarted.get(first.job_id).output == "上野駅 😊"
    assert restarted.get(cancelled.job_id).status == JOB_STATUS_CANCELLED
    assert [event.seq for event in restarted.events()] == list(range(1, len(lines) + 3))
    assert store.path.read_bytes().startswith(raw)


def test_partial_utf8_tail_does_not_block_replay_or_append(tmp_path):
    store = _store(tmp_path)
    first = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    fragment = '{"prompt":"café'.encode()[:-1]
    with store.path.open("ab") as fh:
        fh.write(fragment)
    assert [job.job_id for job in store.pending()] == [first.job_id]
    second = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "second"}))
    assert fragment + b"\n" in store.path.read_bytes()
    restarted = JobStore(store.path)
    assert [job.job_id for job in restarted.pending()] == [first.job_id, second.job_id]
    assert [event.seq for event in restarted.events()] == [1, 2]


@pytest.mark.parametrize("invalid", [
    {"prompt": object()}, {"timeout": float("inf")}, {"temperature": float("nan")},
    {"metadata": {"latencies": [1.0, float("-inf")]}},
])
def test_failed_job_serialization_does_not_leave_partial_record(tmp_path, invalid):
    store = _store(tmp_path)
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    before = store.path.read_bytes()
    with pytest.raises(JobError, match="JSON serializable"):
        store.add(JobSpec(kind=JOB_KIND_ASK, payload=invalid))
    assert store.path.read_bytes() == before
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "second", "temperature": 0.0}))
    assert [event.seq for event in JobStore(store.path).events()] == [1, 2]


def test_queue_allocates_sequence_after_unknown_future_record(tmp_path):
    store = _store(tmp_path)
    first = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    future = first.events[0].to_dict()
    future.update(seq=42, event="future")
    with store.path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(future) + "\n")
    result = run_pending_jobs(store, pool_factory=_pool_factory())
    assert [e.seq for e in result.completed[0].events] == [1, 43, 44]
    assert [e.seq for e in store.events()] == [1, 43, 44]


def test_runner_replays_new_events_without_rescanning_history(tmp_path, monkeypatch):
    store = _store(tmp_path)
    for i in range(12):
        store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": str(i)}))
    decodes = 0
    original = json.loads

    def count_line(line, *args, **kwargs):
        nonlocal decodes
        if isinstance(line, bytes | str) and len(line) > 10:
            decodes += 1
        return original(line, *args, **kwargs)

    monkeypatch.setattr(jobs.json, "loads", count_line)
    result = run_pending_jobs(store, pool_factory=_pool_factory())
    assert len(result.completed) == 12
    # 36 durable events. Allow a second decode at write time, but no
    # repeated full-log scans as we process each request.
    assert decodes <= 72


def test_runner_notices_external_cancellations_and_appends_in_order(tmp_path):
    store = _store(tmp_path)
    first = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    second = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "second"}))
    other = JobStore(store.path)
    created = []

    class UpdatingPool(_FakePool):
        def ask(self, prompt, **kwargs):
            other.cancel(second.job_id)
            created.append(other.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "later"})))
            return super().ask(prompt, **kwargs)

    pool = UpdatingPool()
    result = run_pending_jobs(store, pool_factory=_pool_factory(pool))
    assert [j.job_id for j in result.completed] == [first.job_id]
    assert [j.job_id for j in result.cancelled] == [second.job_id]
    assert [j.job_id for j in result.pending] == [created[0].job_id]
    assert [e.seq for e in other.events()] == list(range(1, 7))
    assert len(pool.calls) == 1


def test_private_replay_cursor_resets_on_queue_replacement(tmp_path):
    store = _store(tmp_path)
    original = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "first"}))
    cursor = jobs._JobReplay()
    cursor.refresh(store.path)
    assert list(cursor.jobs) == [original.job_id]
    replacement = JobStore(tmp_path / "replacement.jsonl")
    other = replacement.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "new"}))
    replacement.path.replace(store.path)
    cursor.refresh(store.path)
    assert list(cursor.jobs) == [other.job_id]
    store.path.write_bytes(b"")
    cursor.refresh(store.path)
    assert not cursor.jobs
    assert cursor.last_seq == 0


@pytest.mark.parametrize("selector,name", [("--role", "summarizer"), ("--recipe", "pr-review")])
def test_cli_dedupe_checks_previously_queued_names_without_flag(
    selector, name, tmp_path, monkeypatch, capsys,
):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    assert main(["jobs", "add", selector, name, "first"]) == 0
    job_id = capsys.readouterr().out.strip()
    assert main(["jobs", "add", selector, name, "--dedupe", "second"]) == 3
    assert "already queued" in capsys.readouterr().err
    assert len(JobStore().pending()) == 1
    assert main(["jobs", "cancel", job_id]) == 0
    assert main(["jobs", "add", selector, name, "--dedupe", "third"]) == 0


def test_cli_dedupe_is_separate_from_an_application_key(tmp_path, monkeypatch):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    store = JobStore()
    store.add(JobSpec(
        kind=JOB_KIND_RECIPE,
        payload={"recipe": "pr-review", "prompt": "first"},
        dedupe_key="summarizer",
    ))
    assert main(["jobs", "add", "--role", "summarizer", "--dedupe", "second"]) == 0
    assert [job.kind for job in store.pending()] == [JOB_KIND_RECIPE, JOB_KIND_ASK]


def test_cli_dedupe_requires_a_name(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    assert main(["jobs", "add", "--dedupe", "Hello"]) == 3
    assert "recipe or role" in capsys.readouterr().err
    assert not JobStore().events()


def test_each_job_publishes_batched_counts_before_the_next_factory_call(tmp_path, providers, env):
    from helpers import make_post

    from freellmpool.quota import QuotaStore
    from freellmpool.router import Pool
    from freellmpool.stats import StatsStore

    store = _store(tmp_path)
    for n, kind in enumerate([JOB_KIND_ASK, JOB_KIND_RECIPE, JOB_KIND_ASK]):
        spec = {"prompt": f"Describe change {n}."}
        if kind == JOB_KIND_RECIPE:
            spec["recipe"] = "pr-review"
        store.add(JobSpec(kind=kind, payload=spec))
    counts = []
    opened = []
    quota_file = tmp_path / "quota.json"
    stats_file = tmp_path / "stats.json"

    def factory():
        quota = QuotaStore(path=quota_file, flush_every=32, flush_interval=3600)
        stats = StatsStore(stats_file, flush_every=32, flush_interval=3600)
        counts.append((sum(quota.snapshot().values()), stats.snapshot()["requests"]))
        pool = Pool(providers[:2], env=env, post=make_post({}), quota=quota, stats_store=stats)
        opened.append(pool)
        return pool

    try:
        result = run_pending_jobs(
            store, pool_factory=factory, record_store=RunRecordStore(tmp_path / "runs.jsonl"),
        )
        assert len(result.completed) == 3
        assert counts == [(0, 0), (1, 1), (2, 2)]
        assert StatsStore(stats_file).snapshot()["requests"] == 3
        assert sum(QuotaStore(path=quota_file).snapshot().values()) == 3
    finally:
        for pool in opened:
            pool.flush()


def test_job_flushes_after_a_dispatch_exception_and_preserves_the_failure(tmp_path):
    store = _store(tmp_path)
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "Hello"}))
    calls = []

    class Interrupted:
        def ask(self, *args, **kwargs):
            raise ValueError("provider busy")

        def flush(self):
            calls.append("flush")
            raise OSError("unavailable counter store")

    result = run_pending_jobs(store, pool_factory=Interrupted)
    assert calls == ["flush"]
    assert len(result.failed) == 1 and "provider busy" in result.failed[0].last_error


def test_queued_explicit_settings_take_precedence_over_role_defaults(tmp_path):
    store = _store(tmp_path)
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={
        "role": "critic", "prompt": "Compare", "system": "Answer in Spanish.",
        "max_tokens": 75, "temperature": 0.0, "routing": "fast",
    }))
    pool = _FakePool()
    run_pending_jobs(store, pool_factory=lambda: pool)
    kwargs = pool.calls[0]["kwargs"]
    assert kwargs["system"] == "Answer in Spanish."
    assert kwargs["routing"] == "fast"
    assert kwargs["max_tokens"] == 75
    assert kwargs["temperature"] == 0.0


@pytest.mark.parametrize("role", [None, "grounded-reader"])
def test_queued_ask_preserves_explicit_task_and_routing_with_or_without_role(tmp_path, role):
    store = _store(tmp_path)
    store.add(JobSpec(kind=JOB_KIND_ASK, payload={
        "role": role, "prompt": "Review", "routing": "spread", "task": "general",
    }))
    pool = _FakePool()
    outcome = run_pending_jobs(store, pool_factory=lambda: pool)
    assert len(outcome.completed) == len(pool.calls) == 1
    kwargs = pool.calls[0]["kwargs"]
    assert kwargs["task"] == "general"
    assert kwargs["routing"] == "spread"


def test_consecutive_queue_adds_do_not_replay_the_entire_log(tmp_path, monkeypatch):
    store = _store(tmp_path)
    decodes = 0
    original = jobs.json.loads

    def counted(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs.json, "loads", counted)
    for i in range(32):
        store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": str(i)}))
    # One normalization per append, with room for one incremental read too.
    assert decodes <= 64
    assert [job.spec["prompt"] for job in JobStore(store.path).jobs()] == list(map(str, range(32)))


def test_queue_appends_notice_other_writers_replacement_and_truncation(tmp_path):
    ids = iter(["a", "b", "c", "a", "a"])
    store = JobStore(tmp_path / "jobs.jsonl", id_factory=ids.__next__)
    spec = JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "hello"})
    store.add(spec)
    JobStore(store.path, id_factory=lambda: "b").add(spec)
    with pytest.raises(DuplicateJobError):
        store.add(spec)
    assert store.add(spec).events[0].seq == 3

    replacement = JobStore(tmp_path / "replacement.jsonl", id_factory=lambda: "d")
    replacement.add(spec)
    replacement.path.replace(store.path)
    assert store.add(spec).events[0].seq == 2
    assert [job.job_id for job in store.jobs()] == ["d", "a"]
    store.path.write_bytes(b"")
    assert store.add(spec).events[0].seq == 1


def test_queue_dedupe_still_observes_current_status_and_payload(tmp_path):
    store = _store(tmp_path)
    spec = JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "hello"}, dedupe_key="work")
    first = store.add(spec)
    first.spec["dedupe_key"] = "edited"
    with pytest.raises(DuplicateJobError):
        store.add(spec)
    JobStore(store.path).cancel(first.job_id)
    next_job = store.add(spec)
    assert next_job.events[0].seq == 3
    assert next_job.job_id != first.job_id


@pytest.mark.parametrize(("argv", "message"), [
    (["--recipe", "pr-reeview", "patch"], "unknown recipe"),
    (["--recipe", "", "patch"], "unknown recipe"),
    (["--recipe", "pr-review", "--role", "summarizer", "patch"], "--role"),
    (["--recipe", "pr-review"], "--input"),
    (["--recipe", "pr-review", "--path", "docs/*"], "--input"),
    (["--recipe", "repo-summary", "notes"], "--path"),
    (["--recipe", "metaswarm-worker-review", "summary"], "--validation-output"),
    (
        ["--recipe", "metaswarm-worker-review", "summary", "--validation-output", "   "],
        "--validation-output",
    ),
    (["--role", "summarizer", "--input", "notes.txt", "summary"], "--recipe"),
    (["--role", "summarizer", "--synthesize", "summary"], "--recipe"),
    (["--opinions", "3", "summary"], "--recipe"),
    (["--role", "", "summary"], "--role"),
    (["--role", "summarizer", "   "], "prompt"),
])
def test_jobs_add_refuses_unrunnable_or_ambiguous_jobs(
    tmp_path, monkeypatch, capsys, argv, message,
):
    from freellmpool.cli import main

    path = tmp_path / "queue.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(path))
    assert main(["jobs", "add", *argv]) == 2
    result = capsys.readouterr()
    assert message in result.err and not result.out
    assert not path.exists()


def test_jobs_add_defers_recipe_file_reads_until_execution(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    path = tmp_path / "queue.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(path))
    monkeypatch.chdir(tmp_path)
    for flags in [
        ["--recipe", "pr-review", "--input", "future.diff"],
        ["--recipe", "metaswarm-worker-review", "notes", "--validation-output-file", "next.log"],
        ["--recipe", "repo-summary", "--path", "future/*.md"],
        ["--recipe", "second-opinion", "--opinions", "4", "--synthesize", "notes"],
    ]:
        assert main(["jobs", "add", *flags]) == 0
    assert not capsys.readouterr().err
    jobs = JobStore(path).pending()
    assert len(jobs) == 4
    assert jobs[0].spec["input"] == "future.diff"
    assert jobs[1].spec["validation_output_file"] == "next.log"
    assert jobs[2].spec["path"] == "future/*.md"
    assert jobs[3].spec["opinions"] == 4 and jobs[3].spec["synthesize"]


def test_jobs_do_not_queue_accidental_synthesis(tmp_path):
    store = _store(tmp_path)
    payload = {"recipe": "second-opinion", "prompt": "Compare two colors", "synthesize": "false"}
    with pytest.raises(JobError, match="synthesize"):
        store.add(JobSpec(kind=JOB_KIND_RECIPE, payload=payload))
    assert not store.pending()


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("status_fields", [{}, {"status": None}, {"status": ""}, {"status": "running"}])
def test_compact_terminal_events_never_dispatch_again(tmp_path, terminal, status_fields):
    path = tmp_path / "jobs.jsonl"
    common = {
        "schema_version": JOB_SCHEMA_VERSION, "id": "compact", "created_at": "2026-01-01T00:00:00Z"
    }
    rows = [
        {**common, "seq": 1, "event": "queued", "spec": {"kind": "ask", "prompt": "fixture"}},
        {**common, "seq": 2, "event": "started", "attempt": 2},
        {**common, "seq": 3, "event": terminal, **status_fields},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    original = path.read_bytes()
    store = JobStore(path)
    job = store.get("compact")
    assert job is not None and job.status == terminal
    assert job.attempt == job.attempt_metadata["number"] == 2
    assert [event.status for event in job.events] == ["pending", "running", terminal]
    assert store.pending() == []
    result = run_pending_jobs(store, pool_factory=lambda: pytest.fail("already terminal"))
    assert result.total_processed == 0 and path.read_bytes() == original


def test_replay_normalizes_mismatched_attempt_numbers_without_dropping_resume_flag(tmp_path):
    path = tmp_path / "jobs.jsonl"
    row = {
        "schema_version": JOB_SCHEMA_VERSION, "id": "compact", "seq": 1,
        "created_at": "2026-01-01T00:00:00Z", "event": "started",
        "attempt": 2, "attempt_metadata": {"number": 1, "resumed": True},
    }
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    job = JobStore(path).get("compact")
    assert job is not None and job.status == JOB_STATUS_RUNNING
    assert job.attempt_metadata == job.events[0].attempt_metadata == {"number": 2, "resumed": True}


@pytest.mark.parametrize("kind", ["ask", "recipe"])
def test_incomplete_output_is_visible_but_not_retried(tmp_path, kind):
    store = JobStore(tmp_path / "jobs.jsonl")
    payload = {"prompt": "demo"}
    if kind == "recipe":
        payload["recipe"] = "pr-review"
    job = store.add(JobSpec(kind, payload))
    records = RunRecordStore(tmp_path / "runs.jsonl", reports_dir=tmp_path / "reports")

    class FakePool:
        def ask(self, *args, **kwargs):
            return Reply("draft", "alpha", "model", {}, finish_reason="length")

    outcome = run_pending_jobs(store, pool_factory=FakePool, record_store=records)
    [completed] = outcome.completed
    assert completed.output == "draft" and completed.job_id == job.job_id
    assert completed.attempt_metadata["finish_reason"] == "length"
    assert "incomplete (length)" in render_run_summary(outcome)
    assert "incomplete (length)" in render_jobs(store.jobs())
    assert not store.pending()


@pytest.mark.parametrize("payload", [{}, {"prompt": None}, {"prompt": "  \t\n"}, {"prompt": 17}])
def test_ask_job_requires_prompt_before_opening_a_pool(tmp_path, payload):
    store = _store(tmp_path)
    invalid = store.add(JobSpec(JOB_KIND_ASK, payload))
    valid = store.add(JobSpec(JOB_KIND_ASK, {"prompt": " 明日 "}))
    pool = _FakePool()
    opened = []

    def factory():
        opened.append(True)
        return pool

    outcome = run_pending_jobs(JobStore(store.path), pool_factory=factory)

    assert [job.job_id for job in outcome.failed] == [invalid.job_id]
    assert "prompt" in (outcome.failed[0].last_error or "")
    assert [job.job_id for job in outcome.completed] == [valid.job_id]
    assert len(opened) == 1
    assert [call["prompt"] for call in pool.calls] == [" 明日 "]


def test_jobs_list_distinguishes_no_matching_status_from_no_jobs(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    assert main(["jobs", "list"]) == 0
    assert "No jobs in queue" in capsys.readouterr().out
    store = JobStore()
    job = store.add(JobSpec(kind=JOB_KIND_ASK, payload={"prompt": "Hello"}))
    before = store.path.read_bytes()
    assert main(["jobs", "list", "--status", "failed"]) == 0
    assert "No jobs match" in capsys.readouterr().out
    assert main(["jobs", "list", "--status", " PENDING, completed "]) == 0
    assert job.job_id in capsys.readouterr().out
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("value", ["", "  ", "cancelld", "pending,nosuch"])
def test_jobs_list_rejects_empty_or_unknown_status_filters(value, tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    assert main(["jobs", "list", "--status", value]) == 2
    result = capsys.readouterr()
    assert "--status" in result.err and not result.out


def test_cancel_before_claim_does_not_leave_a_started_event(tmp_path, monkeypatch):
    store = _store(tmp_path)
    job = store.add(JobSpec(JOB_KIND_ASK, {"prompt": "summarize"}))
    other = JobStore(store.path)
    append = JobStore._append_event_locked

    def cancel_at_claim(self, **kwargs):
        if kwargs["event_type"] == JOB_EVENT_STARTED:
            other.cancel(job.job_id)
        return append(self, **kwargs)

    monkeypatch.setattr(JobStore, "_append_event_locked", cancel_at_claim)
    pool = _FakePool()
    outcome = run_pending_jobs(store, pool_factory=_pool_factory(pool))
    assert not pool.calls
    assert [item.job_id for item in outcome.cancelled] == [job.job_id]
    assert [event.event for event in other.events()] == [JOB_EVENT_QUEUED, JOB_EVENT_CANCELLED]


def test_cancel_during_unavailable_recovery_is_not_deferred(tmp_path):
    store = _store(tmp_path)
    job = store.add(JobSpec(JOB_KIND_RECIPE, {"recipe": "pr-review", "prompt": "summarize"}))
    store._append_event_locked(
        job_id=job.job_id, event_type=JOB_EVENT_STARTED, status=JOB_STATUS_RUNNING,
        spec=job.spec, attempt=1,
    )

    class Records:
        def records(self, *, strict):
            assert strict
            JobStore(store.path).cancel(job.job_id)
            raise OSError("history unavailable")

    pool = _FakePool()
    outcome = run_pending_jobs(store, pool_factory=_pool_factory(pool), record_store=Records())
    assert not pool.calls
    assert not outcome.deferred
    assert [item.job_id for item in outcome.cancelled] == [job.job_id]
    assert not store.pending()


def test_cancel_deferred_job_while_later_job_runs_does_not_request_retry(tmp_path):
    store = _store(tmp_path)
    job = store.add(JobSpec(JOB_KIND_RECIPE, {"recipe": "pr-review", "prompt": "review"}))
    store._append_event_locked(
        job_id=job.job_id, event_type=JOB_EVENT_STARTED, status=JOB_STATUS_RUNNING,
        spec=job.spec, attempt=1,
    )
    later = store.add(JobSpec(JOB_KIND_ASK, {"prompt": "draft"}))

    class Records:
        def records(self, *, strict):
            raise OSError("history unavailable")

    class Pool:
        def ask(self, *args, **kwargs):
            JobStore(store.path).cancel(job.job_id)
            return Reply("done", "demo", "small", {})

    outcome = run_pending_jobs(store, pool_factory=Pool, record_store=Records())
    assert [item.job_id for item in outcome.completed] == [later.job_id]
    assert not outcome.pending
    assert not outcome.deferred
    assert [item.job_id for item in outcome.cancelled] == [job.job_id]


def test_cli_dedupe_recognizes_existing_mixed_case_python_roles(tmp_path, monkeypatch):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    store = JobStore()
    first = store.add(JobSpec(JOB_KIND_ASK, {"role": "SuMMarizer", "prompt": "first"}))
    assert main(["jobs", "add", "--role", "summarizer", "--dedupe", "second"]) == 3
    assert store.jobs() == [first]
    store.cancel(first.job_id)
    assert main(["jobs", "add", "--role", "SUMMARIZER", "--dedupe", "third"]) == 0


def test_python_dedupe_follows_role_lookup_without_folding_application_keys(tmp_path):
    store = _store(tmp_path)
    store.add(JobSpec(JOB_KIND_ASK, {"role": "critic", "prompt": "first"}, dedupe_key="KEY"))
    with pytest.raises(DuplicateJobError):
        store.add(JobSpec(JOB_KIND_ASK, {"role": "CRITIC", "prompt": "next"}), dedupe_by_name=True)
    store.add(JobSpec(JOB_KIND_ASK, {"role": "critic", "prompt": "second"}, dedupe_key="key"))
    assert len(store.pending()) == 2
