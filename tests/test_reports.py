from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from freellmpool.artifacts import (
    RUN_RECORD_KINDS,
    RUN_RECORD_SCHEMA_VERSION,
    RunRecord,
    RunRecordError,
    RunRecordStore,
)
from freellmpool.models import Model, Provider
from freellmpool.quota import QuotaStore
from freellmpool.reports import (
    render_cost_report,
    render_html_report,
    render_markdown_report,
    write_report,
)


def _clock():
    return datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC)


def _store(tmp_path: Path) -> RunRecordStore:
    return RunRecordStore(
        tmp_path / "data" / "run_records.jsonl",
        reports_dir=tmp_path / "data" / "reports",
        clock=_clock,
    )


def test_run_record_schema_supports_all_reportable_kinds():
    for kind in sorted(RUN_RECORD_KINDS):
        record = RunRecord.from_dict(
            {
                "schema_version": RUN_RECORD_SCHEMA_VERSION,
                "run_id": f"20260619T123456Z-{kind.replace('-', '_')}",
                "kind": kind,
                "created_at": "2026-06-19T12:34:56Z",
                "title": f"{kind} report",
                "prompt": "input",
                "output": "output",
            }
        )

        assert record.kind == kind
        assert record.to_dict()["schema_version"] == "1.0.0"


def test_store_is_append_only_and_last_uses_append_order(tmp_path):
    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first", prompt="one", output="old")
    # A malformed line should not become "last" and should not require a pointer file.
    store.path.write_text(
        store.path.read_text(encoding="utf-8") + "{not json}\n",
        encoding="utf-8",
    )
    second = store.append_new(kind="battle", title="second", prompt="two", output="new")

    assert first.run_id == "20260619T123456Z-0001"
    assert second.run_id == "20260619T123456Z-0003"
    assert store.last() == second
    assert store.report_path(second.run_id, "md") == tmp_path / "data" / "reports" / (
        second.run_id + ".md"
    )
    assert store.report_path(second.run_id, "html") == tmp_path / "data" / "reports" / (
        second.run_id + ".html"
    )


def test_append_after_an_unterminated_last_record_keeps_both_records(tmp_path):
    from freellmpool.jobs import _saved_run_record

    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first", output="one")
    # A valid last record whose newline never reached the disk.
    store.path.write_text(store.path.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")

    second = store.append_new(
        kind="recipe", title="second", output="two", metadata={"job_id": "j", "job_attempt": 1}
    )

    assert store.records(strict=True) == [first, second]
    assert _saved_run_record(store, "j", 1) == second  # job recovery still finds it


def test_markdown_preserves_prose_but_redacts_obvious_secrets():
    secret_shapes = (
        "sk-abcdefghijklmnopqrstuvwxyz",
        "sk-or-abcdefghijklmnopqrstuvwxyz",
        "gsk_abcdefghijklmnopqrstuvwxyz",
        "csk-abcdefghijklmnopqrstuvwxyz",
        "nvapi-abcdefghijklmnopqrstuvwxyz",
        "ghp_abcdefghijklmnopqrstuvwxyz",
        "AIzaabcdefghijklmnopqrstuvwxyz",
    )
    record = RunRecord(
        run_id="run-1",
        kind="ask",
        created_at="2026-06-19T12:34:56Z",
        title="Ask report",
        prompt="line one\nline two\nAuthorization: Bearer abcdefghijklmnop",
        output="\n".join(
            [
                "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz",
                *secret_shapes,
                "keep *markdown* prose",
            ]
        ),
    )

    markdown = render_markdown_report(record)

    assert "line one\nline two" in markdown
    assert "keep *markdown* prose" in markdown
    assert "Bearer <redacted>" in markdown
    for secret in secret_shapes:
        assert secret not in markdown
    assert "OPENAI_API_KEY=<redacted>" in markdown
    assert markdown.count("<redacted-api-key>") >= len(secret_shapes)


def test_html_escapes_untrusted_text_and_has_no_external_asset_references():
    record = RunRecord(
        run_id="run-2",
        kind="battle",
        created_at="2026-06-19T12:34:56Z",
        title='Battle "report" <unsafe>',
        prompt='<script src="https://cdn.example/x.js">alert("x")</script>',
        output='quote: "hello" and API_KEY=supersecretvalue',
        items=(
            {
                "label": 'alpha/<b>"model"</b>',
                "provider_id": "alpha",
                "model": 'model"<tag>',
                "text": "visit http://example.test or set script-src none",
                "error": 'bad <img src="https://cdn.example/y.png">',
            },
        ),
    )

    rendered = render_html_report(record)
    lower = rendered.lower()

    assert "&lt;unsafe&gt;" in rendered
    assert "&quot;report&quot;" in rendered
    assert "&lt;script" in rendered
    assert "<script" not in lower
    assert "<img" not in lower
    assert "https://" not in lower
    assert "http://" not in lower
    assert "//cdn" not in lower
    assert "script-src" not in lower
    assert "supersecretvalue" not in rendered
    assert "API_KEY=&lt;redacted&gt;" in rendered


def test_report_cli_list_last_and_open_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path / "data"))
    store = RunRecordStore(clock=_clock)
    first = store.append_new(kind="ask", title="first", output="old")
    second = store.append_new(kind="recipe", title="recipe run", output="new", recipe="pr-review")
    assert first.run_id != second.run_id

    from freellmpool.cli import main

    assert main(["report", "list"]) == 0
    listed = capsys.readouterr().out
    assert first.run_id in listed
    assert second.run_id in listed
    assert "recipe run" in listed

    assert main(["report", "last", "--markdown"]) == 0
    assert "# recipe run" in capsys.readouterr().out

    assert main(["report", "last", "--html", "--path"]) == 0
    html_path = Path(capsys.readouterr().out.strip())
    assert html_path == tmp_path / "data" / "reports" / f"{second.run_id}.html"
    assert html_path.exists()

    monkeypatch.setattr("freellmpool.reports.webbrowser.open", lambda _url: False)
    assert main(["report", "open", second.run_id]) == 0
    opened = Path(capsys.readouterr().out.strip())
    assert opened == html_path


def test_report_last_html_open_falls_back_to_printing_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path / "data"))
    record = RunRecordStore(clock=_clock).append_new(kind="ask", title="latest", output="ok")
    monkeypatch.setattr("freellmpool.reports.webbrowser.open", lambda _url: False)

    from freellmpool.cli import main

    assert main(["report", "last", "--html", "--open"]) == 0

    path = Path(capsys.readouterr().out.strip())
    assert path == tmp_path / "data" / "reports" / f"{record.run_id}.html"
    assert path.exists()


def test_cost_show_uses_recorded_usage_and_local_quota_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path / "data"))
    quota_path = tmp_path / "quota.json"
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(quota_path))
    # ``cost show`` reports today's local quota counters via the default
    # QuotaStore clock, so record quota on that same day instead of pinning this
    # setup to the run-record fixture date.
    QuotaStore(path=quota_path).record("alpha", "alpha-small")
    record = RunRecordStore(clock=_clock).append_new(
        kind="ask",
        title="ask",
        provider_id="alpha",
        model="alpha-small",
        role="coder",
        profile="metaswarm",
        usage={"prompt_tokens": 100, "completion_tokens": 20},
    )
    monkeypatch.setattr(
        "freellmpool.cli.Pool.from_default_config",
        classmethod(lambda cls: (_ for _ in ()).throw(AssertionError("must not call providers"))),
    )

    from freellmpool.cli import main

    assert main(["cost", "show", record.run_id]) == 0
    out = capsys.readouterr().out
    assert "role:     coder" in out
    assert "profile:  metaswarm" in out
    assert "tokens:   100 in / 20 out" in out
    assert "alpha/alpha-small: used 1/" in out
    assert "estimated not spent" in out

    assert main(["cost", "show", "missing-run"]) == 3
    assert "report list" in capsys.readouterr().err


def test_cost_renderer_uses_local_catalog_quota_and_item_usage(tmp_path):
    quota = QuotaStore(path=tmp_path / "quota.json", clock=_clock)
    quota.record("alpha", "alpha-small")
    catalog = [
        Provider(
            id="alpha",
            label="Alpha",
            adapter="openai",
            base_url="https://alpha.test/v1",
            auth="none",
            models=(Model("alpha-small", rpd=2),),
        )
    ]
    record = RunRecord(
        run_id="run-3",
        kind="second-opinion",
        created_at="2026-06-19T12:34:56Z",
        title="panel",
        usage={"prompt_tokens": 1, "completion_tokens": 2},
        items=(
            {
                "provider_id": "alpha",
                "model": "alpha-small",
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            },
        ),
    )

    out = render_cost_report(record, quota=quota, catalog=catalog)

    assert "tokens:   4 in / 6 out" in out
    assert "alpha/alpha-small: used 1/2 today" in out


def test_report_files_are_written_to_deterministic_paths(tmp_path):
    store = _store(tmp_path)
    record = store.append_new(kind="job", title="job report", output="done")

    md_path = write_report(record, "md", store=store)
    html_path = write_report(record, "html", store=store)

    assert md_path == tmp_path / "data" / "reports" / f"{record.run_id}.md"
    assert html_path == tmp_path / "data" / "reports" / f"{record.run_id}.html"
    assert md_path.read_text(encoding="utf-8").startswith("# job report")
    assert html_path.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_append_after_an_unreadable_tail_keeps_both_records(tmp_path, monkeypatch):
    """When the newline check cannot read the tail, the append still starts a new
    line rather than risk joining an unterminated record."""
    from freellmpool.artifacts import lacks_final_newline

    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first", output="one")
    store.path.write_text(store.path.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
    real_open = Path.open

    def failing_tail_read(self, mode="r", *args, **kwargs):
        if self == store.path and mode == "rb":
            raise PermissionError(13, "Permission denied")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_tail_read)
    second = store.append_new(kind="ask", title="second", output="two")
    monkeypatch.setattr(Path, "open", real_open)

    assert store.records(strict=True) == [first, second]
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert lacks_final_newline(empty) is False
    assert lacks_final_newline(tmp_path / "missing.jsonl") is False


def test_run_records_recover_after_truncated_utf8_and_missing_newline(tmp_path):
    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first", output="old")
    store.path.write_bytes(store.path.read_bytes().rstrip(b"\n"))
    second = store.append_new(kind="ask", title="second", output="new")
    assert store.records() == [first, second]
    with store.path.open("ab") as fh:
        fh.write('{"output":"café'.encode()[:-1])
    assert store.last() == second
    third = store.append_new(kind="ask", title="third", output="fresh")
    assert store.records() == [first, second, third]
    assert third.run_id.endswith("-0004")


def test_bounded_report_queries_decode_only_needed_records(tmp_path, monkeypatch):
    import json

    store = _store(tmp_path)
    entries = [store.append_new(kind="ask", title=str(i)) for i in range(24)]
    loads = json.loads
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return loads(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counted)
    assert store.last() == entries[-1]
    assert calls == 1
    assert store.recent(3) == entries[-3:]
    assert calls == 4
    assert store.get(entries[0].run_id) == entries[0]
    assert calls == 5


def test_recent_reports_preserve_order_across_large_utf8_records_and_torn_lines(tmp_path):
    import json

    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True)
    records = [
        RunRecord(run_id=str(i), kind="ask", title=str(i), created_at="", output=text)
        for i, text in enumerate(["early", "café 🙂" * 24000, "late", "final"])
    ]
    raw = [json.dumps(record.to_dict(), ensure_ascii=False).encode() for record in records]
    store.path.write_bytes(b"\r\n".join([raw[0], b"", raw[1], b"{", raw[2], b"[]", raw[3]]))
    assert store.recent(3) == records[-3:]
    assert store.last() == records[-1]
    with store.path.open("ab") as fh:
        fh.write(b'\n{"title":"caf\xc3')
    assert store.last() == records[-1]
    assert store.recent(3) == records[-3:]
    assert store.recent(20) == store.recent(0) == store.records() == records


def test_restored_subset_keeps_its_identifiers_unique(tmp_path):
    original = _store(tmp_path)
    original.append_new(kind="ask", title="first")
    second = original.append_new(kind="ask", title="second")
    restored = RunRecordStore(tmp_path / "restored.jsonl", clock=_clock)
    restored.append(second)
    third = restored.append_new(kind="ask", title="third")
    fourth = RunRecordStore(restored.path, clock=_clock).append_new(kind="ask", title="fourth")

    assert third.run_id.endswith("-0003") and fourth.run_id.endswith("-0004")
    for record in (second, third, fourth):
        assert restored.get(record.run_id) == record


def test_generated_run_id_and_record_time_share_a_single_clock_sample(tmp_path):
    from datetime import timedelta

    moments = iter([_clock(), _clock() + timedelta(seconds=1)])
    store = RunRecordStore(tmp_path / "history.jsonl", clock=lambda: next(moments))
    record = store.append_new(kind="ask", title="first")
    assert record.created_at == "2026-06-19T12:34:56Z"
    assert record.run_id == "20260619T123456Z-0001"


def test_report_appends_reuse_a_sequence_only_until_an_external_change(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.append_new(kind="ask", title="first")
    original = Path.open
    scans = 0

    def tracked(path, mode="r", *args, **kwargs):
        nonlocal scans
        if path == store.path and mode == "r":
            scans += 1
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked)
    for i in range(15):
        store.append_new(kind="recipe", title=str(i))
    assert scans <= 1
    external = RunRecordStore(store.path, clock=_clock)
    external.append_new(kind="recipe", title="other")
    assert store.append_new(kind="ask", title="next").run_id.endswith("-0018")
    replacement = RunRecordStore(tmp_path / "replacement.jsonl", clock=_clock)
    replacement.append_new(kind="recipe", title="replacement")
    replacement.path.replace(store.path)
    assert store.append_new(kind="ask", title="next").run_id.endswith("-0002")


def test_restored_sequence_reads_top_level_id_not_other_run_references(tmp_path):
    store = _store(tmp_path)
    record = RunRecord(
        run_id="20260619T123456Z-0035", created_at="", kind="recipe", title="old",
        metadata={"run_id": "20260619T123456Z-0001"},
    )
    store.append(record)
    assert store.append_new(kind="ask", title="next").run_id.endswith("-0036")


def test_unserializable_report_does_not_change_previous_history(tmp_path):
    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first")
    original = store.path.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        store.append_new(kind="ask", title="bad", metadata={"out": tmp_path})
    assert store.path.read_bytes() == original
    second = store.append_new(kind="ask", title="next")
    assert second.run_id.endswith("-0002")
    assert store.records(strict=True) == [first, second]


def test_strict_history_distinguishes_missing_from_unreadable(tmp_path, monkeypatch):
    store = _store(tmp_path)
    assert store.records(strict=True) == []
    store.append_new(kind="ask", title="first")
    original = Path.open

    def unavailable(path, mode="r", *args, **kwargs):
        if path == store.path:
            raise PermissionError("temporarily unavailable")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unavailable)
    assert store.records() == [] and store.last() is None
    with pytest.raises(PermissionError):
        store.records(strict=True)


def test_item_only_usage_is_visible_in_both_report_formats():
    record = RunRecord(
        run_id="items", kind="battle", title="Comparisons", created_at="",
        items=({"usage": {"prompt_tokens": 13, "completion_tokens": 5}},),
    )
    markdown = render_markdown_report(record)
    assert "`13` prompt tokens" in markdown and "`5` completion tokens" in markdown
    assert "13 prompt tokens, 5 completion tokens" in render_html_report(record)


def test_queue_recipe_and_battle_usage_reach_cli_cost_without_double_counting(
    tmp_path, providers, env, quota, monkeypatch, capsys,
):
    from helpers import make_post

    from freellmpool.battle import run_battle, write_battle_record
    from freellmpool.cli import main
    from freellmpool.jobs import JobSpec, JobStore, run_pending_jobs
    from freellmpool.reports import usage_totals
    from freellmpool.router import Pool

    records = _store(tmp_path)
    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(records.path))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_FILE", str(tmp_path / "quota.json"))
    post = make_post({})
    pool = Pool(providers[:2], env=env, quota=quota, post=post)
    jobs = JobStore(tmp_path / "jobs.jsonl")
    for recipe in ("pr-review", "second-opinion"):
        jobs.add(JobSpec(kind="recipe", payload={
            "recipe": recipe, "prompt": "Compare", "opinions": 2, "synthesize": True,
        }))
    outcome = run_pending_jobs(jobs, pool_factory=lambda: pool, record_store=records)
    assert len(outcome.completed) == 2, [job.last_error for job in outcome.failed]
    write_battle_record(run_battle(pool, "Compare", n=2, synthesize=True), store=records)
    assert len(post.calls) == 7
    assert [usage_totals(record) for record in records.records()] == [(3, 5), (9, 15), (9, 15)]
    assert main(["cost", "show", records.last().run_id]) == 0
    assert "9 in / 15 out" in capsys.readouterr().out


def test_cached_recipe_does_not_count_reported_tokens_a_second_time(tmp_path):
    from freellmpool.models import Reply
    from freellmpool.recipes import get_recipe, run_recipe, write_recipe_record
    from freellmpool.reports import usage_totals

    class CachedPool:
        def ask(self, *args, **kwargs):
            return Reply(
                text="ok", provider_id="local", model="orchid", raw={}, cached=True,
                prompt_tokens=13, completion_tokens=5,
            )

    run = run_recipe(CachedPool(), get_recipe("pr-review"), input_text="Compare")
    record = write_recipe_record(run, store=_store(tmp_path))
    assert usage_totals(record) == (0, 0)


@pytest.mark.parametrize("change", [
    {"run_id": ""}, {"kind": "unknown"}, {"usage": {"cost": float("inf")}},
    {"items": ({"usage": {"cost": float("nan")}},)},
])
def test_append_never_accepts_an_unreplayable_or_non_json_report(tmp_path, change):
    from dataclasses import replace

    store = _store(tmp_path)
    first = store.append_new(kind="ask", title="first")
    original = store.path.read_bytes()
    with pytest.raises(RunRecordError):
        store.append(replace(first, **change))
    assert store.path.read_bytes() == original
    second = store.append_new(kind="ask", title="next")
    assert second.run_id.endswith("-0002")
    assert RunRecordStore(store.path).records(strict=True) == [first, second]


def test_new_report_rejects_nonfinite_metadata_before_writing(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RunRecordError):
        store.append_new(kind="recipe", title="review", metadata={"estimate": float("-inf")})
    assert not store.path.exists()
    assert store.append_new(kind="recipe", title="review").run_id.endswith("-0001")


def test_report_open_resolves_imported_dotted_ids_and_preserves_file_precedence(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path / "data"))
    store = RunRecordStore()
    record = store.append(RunRecord(run_id="summary.2", kind="ask", created_at="", title="Part 2"))
    opened = []
    monkeypatch.setattr("freellmpool.reports.open_report_path", opened.append)
    assert main(["report", "open", record.run_id]) == 0
    assert opened == [store.report_path(record.run_id, "html")]
    assert opened[0].is_file()

    local = Path(record.run_id)
    local.write_text("Local report")
    assert main(["report", "open", record.run_id]) == 0
    assert opened[-1].resolve() == local.resolve()
    assert main(["report", "open", "absent.md"]) == 3
    assert "report not found: absent.md" in capsys.readouterr().err
    assert len(opened) == 2


def test_cost_hints_include_shared_usage_once_and_support_single_pass_catalogs(tmp_path):
    quota = QuotaStore(path=tmp_path / "quota.json", clock=_clock)
    quota.record("team", "retired", 7)
    quota.record("team", "first", 1)
    quota.record("team", "second", 2)
    quota.record("team-extra", "first", 99)
    team = Provider(
        id="team", label="Team", adapter="openai", base_url="https://team.test/v1",
        models=(Model("first", rpd=9), Model("second", rpd=3)), rpd=10,
    )
    record = RunRecord(
        run_id="multi", kind="second-opinion", created_at="", title="Panel",
        provider_id="team", model="first",
        items=(
            {"provider_id": "team", "model": "second"},
            {"provider_id": "team", "model": "first"},
        ),
    )
    out = render_cost_report(record, quota=quota, catalog=iter([team]))
    assert out == render_cost_report(record, quota=quota, catalog=[team])
    assert out.count("team/first: used 1/9 today") == 1
    assert out.count("team/second: used 2/3 today") == 1
    assert out.count("team (shared): used 10/10 today") == 1


def test_imported_usage_does_not_subtract_or_invent_tokens():
    from freellmpool.reports import usage_totals

    record = RunRecord(
        run_id="example", kind="recipe", created_at="", title="Demo",
        usage={"prompt_tokens": -1, "completion_tokens": " 9 "},
        items=(
            {"usage": {"prompt_tokens": "12", "completion_tokens": True}},
            {"usage": {"prompt_tokens": "unknown", "completion_tokens": -2}},
        ),
    )
    assert usage_totals(record) == (12, 9)


@pytest.mark.parametrize("fmt", ["html", "HTM", ".html", ".HTM", "HtMl", "markdown", ".MD"])
def test_report_renderer_tracks_normalized_file_type(tmp_path, fmt):
    store = _store(tmp_path)
    record = store.append_new(kind="job", title="Part 2", output="done")
    path = write_report(record, fmt, store=store)
    render = render_html_report if path.suffix == ".html" else render_markdown_report
    assert path.read_text(encoding="utf-8") == render(record)


@pytest.mark.parametrize("as_html", [False, True])
def test_report_last_renders_once_and_echoes_saved_content(tmp_path, monkeypatch, capsys, as_html):
    from unittest.mock import patch

    from freellmpool import reports
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    store = RunRecordStore()
    record = store.append_new(kind="job", title="Saved", output="Café & tea")
    fmt = "html" if as_html else "md"
    method = "render_html_report" if as_html else "render_markdown_report"
    with patch.object(reports, method, wraps=getattr(reports, method)) as render:
        assert main(["report", "last", "--html" if as_html else "--markdown"]) == 0
        assert render.call_count == 1
    document = store.report_path(record.run_id, fmt).read_text(encoding="utf-8")
    assert capsys.readouterr().out == document + ("\n" if as_html else "")


@pytest.mark.parametrize("command", ["last", "open"])
def test_report_cli_diagnoses_a_failed_write_without_opening(
    tmp_path, monkeypatch, capsys, command
):
    from freellmpool.cli import main

    blocked = tmp_path / "file"
    blocked.write_text("original")
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FREELLMPOOL_REPORT_DIR", str(blocked))
    monkeypatch.setattr("freellmpool.reports.open_report_path", lambda *_: pytest.fail("opened"))
    record = RunRecordStore().append_new(kind="ask", title="example")
    args = ["last", "--open", "--html"] if command == "last" else ["open", record.run_id]
    assert main(["report", *args]) == 3
    output = capsys.readouterr()
    assert "report" in output.err and "write" in output.err
    assert not output.out and blocked.read_text() == "original"


def test_strict_individual_lookups_distinguish_empty_and_unreadable_logs(tmp_path):
    import pytest

    store = RunRecordStore(tmp_path / "history.jsonl")
    assert store.recent(strict=True) == []
    assert store.last(strict=True) is None
    assert store.get("fixture", strict=True) is None
    store.path.mkdir()
    assert store.recent() == [] and store.last() is None and store.get("fixture") is None
    with pytest.raises(OSError):
        store.recent(strict=True)
    with pytest.raises(OSError):
        store.last(strict=True)
    with pytest.raises(OSError):
        store.get("fixture", strict=True)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
def test_restored_run_reserves_its_id_after_an_editor_encoding_change(tmp_path, encoding):
    import json

    store = RunRecordStore(tmp_path / "restored.jsonl", clock=_clock)
    prior = RunRecord(
        run_id="20260619T123456Z-0002", kind="ask", title="restored", created_at="",
    )
    # A complete imported record is readable even without a trailing separator.
    store.path.write_bytes(json.dumps(prior.to_dict()).encode(encoding))
    assert store.get(prior.run_id) == store.last() == prior
    new = store.append_new(kind="ask", title="new")
    assert new.run_id.endswith("-0003")
    assert store.get(prior.run_id) == prior
    assert store.get(new.run_id) == new
    assert store.records() == store.recent(2) == [prior, new]


@pytest.mark.parametrize("kind", ["recipe", "battle"])
def test_cost_show_includes_panel_and_distinct_synthesis_targets(
    tmp_path, monkeypatch, capsys, kind,
):
    from helpers import make_post

    from freellmpool.battle import run_battle, write_battle_record
    from freellmpool.cli import main
    from freellmpool.recipes import get_recipe, run_recipe, write_recipe_record
    from freellmpool.router import Pool

    records = _store(tmp_path)
    quota = QuotaStore(tmp_path / "quota.json", flush_every=1)
    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(records.path))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(quota.path))
    # The two smaller windows fit the first battle round, not the synthesis.
    catalog = [
        Provider(
            id=name, label=name, adapter="openai", base_url=f"https://{name}.test/v1",
            auth="none", models=(Model("local-small", context=context, rpd=50),),
        )
        for name, context in [("alpha", 545), ("bravo", 545), ("delta", 8192)]
    ]
    pool = Pool(catalog, env={}, post=make_post({}), quota=quota)
    if kind == "recipe":
        run = run_recipe(
            pool, get_recipe("second-opinion"), input_text="Compare labels",
            opinions=2, max_tokens=64, synthesize=True,
        )
        write_recipe_record(run, store=records)
    else:
        result = run_battle(pool, "Compare labels", n=2, routing="legacy", synthesize=True)
        assert result.synthesis and result.synthesis.provider_id == "delta"
        assert {answer.provider_id for answer in result.answers} == {"alpha", "bravo"}
        write_battle_record(result, store=records)
    restored = records.last()
    assert main(["cost", "show", restored.run_id]) == 0
    output = capsys.readouterr().out
    assert "9 in / 15 out" in output
    for key, count in quota.snapshot().items():
        target = key.replace("::", "/", 1)
        assert output.count(f"{target}: used {count}/") == 1


def test_cost_report_uses_runtime_provider_limits_by_default(tmp_path, monkeypatch):
    from dataclasses import replace

    from freellmpool import plugins, reports

    base = Provider(
        id="demo", label="Demo", adapter="openai", auth="none",
        base_url="https://demo.test/v1", models=(Model("leaf", rpd=2),), rpd=3,
    )
    plugin = replace(base, models=(Model("leaf", rpd=12),), rpd=13)
    monkeypatch.setattr(reports, "load_catalog", lambda **_: [base])
    monkeypatch.setattr(plugins, "registered_providers", lambda: [plugin])
    record = RunRecord(
        run_id="run-flowers", kind="second-opinion", title="Flowers",
        created_at="2026-06-19T12:34:56Z", provider_id="demo", model="leaf",
    )
    quota = QuotaStore(path=tmp_path / "quota.json", clock=_clock)
    quota.record("demo", "leaf")
    rendered = render_cost_report(record, quota=quota)
    assert "demo/leaf: used 1/12 today" in rendered
    assert "demo (shared): used 1/13 today" in rendered
    assert "demo/leaf: used 1/2 today" in render_cost_report(record, quota=quota, catalog=[base])


@pytest.mark.parametrize("fmt", ["html", "md"])
def test_partial_report_write_preserves_previous_document(tmp_path, monkeypatch, fmt):
    import io

    store = _store(tmp_path)
    record = store.append_new(kind="recipe", title="Draft", output="Coffee and tea")
    path = write_report(record, fmt, store=store)
    before = path.read_bytes()
    original = io.open

    def limited_open(file, mode="r", *args, **kwargs):
        handle = original(file, mode, *args, **kwargs)
        if mode == "w":
            write = handle.write

            def partial(text):
                write(text[:12])
                raise OSError("temporary storage shortage")

            handle.write = partial
        return handle

    with monkeypatch.context() as m:
        m.setattr(io, "open", limited_open)
        with pytest.raises(OSError, match="storage shortage"):
            write_report(record, fmt, store=store)
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_restored_multilingual_history_splits_on_characters_not_bytes(tmp_path, encoding, ending):
    import json

    store = RunRecordStore(tmp_path / "restored.jsonl", clock=_clock)
    records = [
        RunRecord(
            run_id=f"20260619T123456Z-{n:04d}", kind="ask", title="Notes", created_at="", output=text,
        )
        for n, text in [(8, "上野駅・笊•注"), (9, "Welcome 😊")]
    ]
    # Both outputs contain a 0x0A byte inside a non-newline character.
    lines = [json.dumps(row.to_dict(), ensure_ascii=False) for row in records]
    raw = ("\ufeff" + "\n".join(lines) + ending).encode(encoding)
    store.path.write_bytes(raw)
    assert store.last() == records[-1]
    assert store.records() == records
    added = store.append_new(kind="ask", title="next")
    assert added.run_id.endswith("-0010")
    assert store.path.read_bytes().startswith(raw)
    restarted = RunRecordStore(store.path, clock=_clock)
    assert restarted.records() == restarted.recent(3) == [*records, added]
    assert restarted.get(records[0].run_id) == records[0]
    assert restarted.append_new(kind="ask", title="again").run_id.endswith("-0011")
