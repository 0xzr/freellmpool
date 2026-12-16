from __future__ import annotations

import json
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from freellmpool.artifacts import RunRecordStore
from freellmpool.models import Reply
from freellmpool.panel import PanelAnswer, PanelResult
from freellmpool.recipes import (
    RECIPE_SCHEMA_VERSION,
    MissingRecipeVariableError,
    get_recipe,
    list_recipes_json,
    render_prompt,
    run_recipe,
    write_recipe_record,
)

ROOT = Path(__file__).resolve().parents[1]


def test_recipe_list_json_has_stable_versioned_schema():
    payload = list_recipes_json()

    assert payload["schema_version"] == RECIPE_SCHEMA_VERSION
    names = {recipe["name"] for recipe in payload["recipes"]}
    assert {
        "second-opinion",
        "pr-review",
        "repo-summary",
        "launch-copy-critic",
        "metaswarm-worker-review",
    } <= names
    for recipe in payload["recipes"]:
        assert {
            "name",
            "version",
            "description",
            "role",
            "input_mode",
            "output_mode",
            "example",
        } <= set(recipe)


def test_recipe_json_files_include_required_schema_fields():
    for path in (ROOT / "src" / "freellmpool" / "recipes").glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["schema_version"] == RECIPE_SCHEMA_VERSION
        assert data["version"]
        assert data["example"].startswith("freellmpool recipe run ")
        assert isinstance(data["variables"], list)


def test_recipe_show_and_list_cli(capsys):
    from freellmpool.cli import main

    assert main(["recipe", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == RECIPE_SCHEMA_VERSION

    assert main(["recipe", "show", "pr-review"]) == 0
    out = capsys.readouterr().out
    assert "pr-review" in out
    assert "example:" in out


def test_recipe_run_text_file_uses_pool_ask(monkeypatch, tmp_path, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    patch = tmp_path / "patch.diff"
    patch.write_text("diff --git a/app.py b/app.py\n", encoding="utf-8")
    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return Reply(text="revise: missing test", provider_id="fake", model="critic", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "pr-review", "--input", str(patch)]) == 0

    assert "diff --git" in captured["prompt"]
    assert captured["kwargs"]["routing"] == "quality"
    assert captured["kwargs"]["max_tokens"] == 1024
    assert "critical reviewer" in captured["kwargs"]["system"].lower()
    assert "revise: missing test" in capsys.readouterr().out


def test_recipe_run_can_write_run_record(monkeypatch, tmp_path):
    recipe = get_recipe("pr-review")

    class FakePool:
        def ask(self, prompt, **kwargs):
            return Reply(text="revise: missing test", provider_id="fake", model="critic", raw={})

    run = run_recipe(FakePool(), recipe, input_text="diff --git a/app.py b/app.py")
    store = RunRecordStore(tmp_path / "records.jsonl", reports_dir=tmp_path / "reports")

    record = write_recipe_record(run, store=store)

    assert record.kind == "recipe"
    assert record.recipe == "pr-review"
    assert "diff --git" in record.prompt
    assert record.provider_id == "fake"
    assert store.last() == record


def test_recipe_run_second_opinion_uses_panel_helper(monkeypatch):
    import freellmpool.recipes as recipes

    calls = {}

    def fake_run_panel(pool, *, prompt, **kwargs):
        calls["pool"] = pool
        calls["prompt"] = prompt
        calls["kwargs"] = kwargs
        return PanelResult(
            prompt=prompt,
            requested_count=2,
            selected_count=1,
            max_tokens=512,
            answers=(
                PanelAnswer(
                    provider_id="alpha",
                    model="a",
                    label="alpha/a",
                    family="alpha",
                    text="ok",
                    latency_ms=1,
                ),
            ),
        )

    monkeypatch.setattr(recipes, "run_panel", fake_run_panel)

    recipe = get_recipe("second-opinion")
    result = run_recipe(object(), recipe, input_text="is this design solid?", opinions=2)

    assert calls["kwargs"]["n"] == 2
    assert calls["kwargs"]["routing"] == "quality"
    assert "independent answer" in calls["kwargs"]["system"].lower()
    assert "is this design solid?" in calls["prompt"]
    assert "freellmpool panel" in result.output


def test_panel_recipe_with_no_successful_answer_is_an_error(monkeypatch):
    import freellmpool.recipes as recipes
    from freellmpool.recipes import RecipeError

    def panel_with(*answers):
        def fake_run_panel(pool, *, prompt, **kwargs):
            return PanelResult(
                prompt=prompt,
                requested_count=2,
                selected_count=len(answers),
                max_tokens=512,
                answers=answers,
            )

        return fake_run_panel

    recipe = get_recipe("second-opinion")
    monkeypatch.setattr(recipes, "run_panel", panel_with())
    with pytest.raises(RecipeError, match="no eligible provider"):
        run_recipe(object(), recipe, input_text="q", opinions=2)

    failed = PanelAnswer(
        provider_id="alpha", model="a", label="alpha/a", family="alpha",
        text=None, latency_ms=1, error="HTTP 429",
    )
    monkeypatch.setattr(recipes, "run_panel", panel_with(failed))
    with pytest.raises(RecipeError, match="alpha/a: HTTP 429"):
        run_recipe(object(), recipe, input_text="q", opinions=2)


def test_recipe_run_can_read_stdin(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            return Reply(text="copy critique", provider_id="fake", model="critic", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "launch copy from stdin")

    assert main(["recipe", "run", "launch-copy-critic"]) == 0

    assert "launch copy from stdin" in captured["prompt"]
    assert "copy critique" in capsys.readouterr().out


def test_recipe_run_repo_summary_path_glob(monkeypatch, tmp_path, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    source = tmp_path / "module.py"
    source.write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return Reply(text="repo summary", provider_id="fake", model="summarizer", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "repo-summary", "--path", str(tmp_path / "*.py")]) == 0

    assert str(source) in captured["prompt"]
    assert "def hello" in captured["prompt"]
    assert captured["kwargs"]["routing"] == "spread"
    assert "repo summary" in capsys.readouterr().out


def test_recipe_run_metaswarm_requires_validation_output(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    class FailPool:
        def ask(self, *args, **kwargs):
            raise AssertionError("provider should not be called when variables are missing")

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FailPool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "metaswarm-worker-review", "worker summary"]) == 3

    assert "missing recipe variable(s): validation_output" in capsys.readouterr().err


def test_recipe_missing_variables_lists_all_names():
    recipe = get_recipe("metaswarm-worker-review")

    try:
        render_prompt(recipe, {"input": "", "validation_output": ""})
    except MissingRecipeVariableError as exc:
        message = str(exc)
    else:
        raise AssertionError("expected missing variables")

    assert "input" in message
    assert "validation_output" in message


def test_recipe_run_provider_exhaustion_is_cli_error(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.errors import NoProvidersConfigured
    from freellmpool.router import Pool

    class EmptyPool:
        def ask(self, *args, **kwargs):
            raise NoProvidersConfigured("no provider has an API key set")

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: EmptyPool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "pr-review", "patch"]) == 3

    assert "no provider has an API key set" in capsys.readouterr().err


def test_recipe_run_metaswarm_accepts_validation_output(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return Reply(text="approve", provider_id="fake", model="critic", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert (
        main(
            [
                "recipe",
                "run",
                "metaswarm-worker-review",
                "worker summary",
                "--validation-output",
                "pytest passed",
            ]
        )
        == 0
    )

    assert "worker summary" in captured["prompt"]
    assert "pytest passed" in captured["prompt"]
    assert "approve" in capsys.readouterr().out


def test_recipe_bad_name_and_missing_input_are_distinct(monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "nope", "input"]) == 3
    assert "unknown recipe 'nope'" in capsys.readouterr().err

    assert main(["recipe", "run", "pr-review"]) == 3
    assert "requires prompt text, stdin, --input <file>, or --path <glob>" in capsys.readouterr().err


def test_recipe_package_data_is_in_build_config():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"][
        "force-include"
    ]
    sdist_force_include = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"][
        "force-include"
    ]

    for name in (
        "second-opinion",
        "pr-review",
        "repo-summary",
        "launch-copy-critic",
        "metaswarm-worker-review",
    ):
        source = f"src/freellmpool/recipes/{name}.json"
        assert source in wheel_force_include
        assert source in sdist_force_include


# --- path-input confinement (reported in #155 by @ujjwalD16) ---------------------------


def _recipe_pool(captured):
    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            return Reply(text="summary", provider_id="fake", model="m", raw={})

    return FakePool()


def test_path_payload_confined_to_root_rejects_outside_absolute_glob(tmp_path):
    from freellmpool.recipes import RecipePathError, collect_recipe_input

    root = tmp_path / "project"
    root.mkdir()
    (root / "inside.py").write_text("INSIDE_MARKER\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE_MARKER\n", encoding="utf-8")
    recipe = get_recipe("repo-summary")

    try:
        collect_recipe_input(recipe, path=str(outside / "*.txt"), path_root=root.resolve())
    except RecipePathError as exc:
        assert "outside the project root" in str(exc)
    else:  # pragma: no cover - the assertion is the test
        raise AssertionError("outside glob must be rejected")

    text, _ = collect_recipe_input(recipe, path="*.py", path_root=root.resolve())
    assert "INSIDE_MARKER" in text


def test_path_payload_blocks_symlink_escape_from_root(tmp_path):
    from freellmpool.recipes import RecipePathError, collect_recipe_input

    root = tmp_path / "project"
    root.mkdir()
    target = tmp_path / "keys.txt"
    target.write_text("ESCAPED_MARKER\n", encoding="utf-8")
    (root / "link.txt").symlink_to(target)
    recipe = get_recipe("repo-summary")

    try:
        collect_recipe_input(recipe, path="*.txt", path_root=root.resolve())
    except RecipePathError:
        pass
    else:  # pragma: no cover
        raise AssertionError("a symlink pointing outside the root must not be read")


def test_path_payload_skips_dotenv_and_pem_even_when_named(tmp_path, monkeypatch):
    from freellmpool.recipes import RecipePathError, collect_recipe_input

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("ENV_MARKER=1\n", encoding="utf-8")
    (project / "server.pem").write_text("PEM_MARKER\n", encoding="utf-8")
    recipe = get_recipe("repo-summary")

    for name in (".env", "server.pem"):
        try:
            collect_recipe_input(recipe, path=str(project / name))
        except RecipePathError as exc:
            assert "credential" in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"{name} must never be read")


def test_path_payload_never_reads_freellmpool_config_dir(tmp_path, monkeypatch):
    from freellmpool.recipes import RecipePathError, collect_recipe_input

    home = tmp_path / "home"
    config_dir = home / ".config" / "freellmpool"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[keys]\nGROQ_API_KEY = "CONFIG_MARKER"\n')
    monkeypatch.setenv("HOME", str(home))
    recipe = get_recipe("repo-summary")

    try:
        collect_recipe_input(recipe, path=str(config_dir / "*.toml"))
    except RecipePathError:
        pass
    else:  # pragma: no cover
        raise AssertionError("freellmpool's own config must never be read into a prompt")


def test_project_local_config_override_hides_only_that_file(tmp_path, monkeypatch):
    from freellmpool.recipes import collect_recipe_input

    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("README_MARKER\n")
    (project / "config.toml").write_text('[keys]\nGROQ_API_KEY = "CONFIG_MARKER"\n')
    (project / "keys.toml").write_text('KEYS_MARKER = "x"\n')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(project / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(project / "keys.toml"))
    recipe = get_recipe("repo-summary")

    payload, _ = collect_recipe_input(recipe, path=str(project / "*"))

    assert "README_MARKER" in payload
    assert "CONFIG_MARKER" not in payload
    assert "KEYS_MARKER" not in payload


def test_path_payload_caps_file_size_and_count(tmp_path, monkeypatch):
    import freellmpool.recipes as recipes_module
    from freellmpool.recipes import collect_recipe_input

    monkeypatch.setattr(recipes_module, "_MAX_PATH_FILE_BYTES", 10)
    monkeypatch.setattr(recipes_module, "_MAX_PATH_FILES", 2)
    for i in range(4):
        (tmp_path / f"f{i}.txt").write_text("x" * 50, encoding="utf-8")
    recipe = get_recipe("repo-summary")

    text, _ = collect_recipe_input(recipe, path=str(tmp_path / "*.txt"))
    assert text.count("<truncated>") == 2
    assert "<stopped after 2 files" in text
    assert "x" * 11 not in text


def test_project_root_honors_env(tmp_path, monkeypatch):
    from freellmpool.recipes import project_root

    monkeypatch.chdir(tmp_path)
    assert project_root({}) == tmp_path.resolve()
    other = tmp_path / "other"
    other.mkdir()
    assert project_root({"FREELLMPOOL_PROJECT_ROOT": str(other)}) == other.resolve()


def test_cli_recipe_path_outside_cwd_still_works(monkeypatch, tmp_path, capsys):
    """The CLI runs with the user's authority: no project-root confinement."""
    from freellmpool.cli import main
    from freellmpool.router import Pool

    (tmp_path / "module.py").write_text("CLI_MARKER = 1\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    captured: dict[str, str] = {}
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: _recipe_pool(captured)))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "repo-summary", "--path", str(tmp_path / "*.py")]) == 0
    assert "CLI_MARKER" in captured["prompt"]


def test_explicit_recipe_files_skip_credentials(monkeypatch, tmp_path, capsys):
    """`--input` and `--validation-output-file` get the glob's credential deny list."""
    from freellmpool.cli import main
    from freellmpool.router import Pool

    (tmp_path / ".env").write_text("ENV_MARKER=1\n", encoding="utf-8")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "server.pem").write_text("PEM_MARKER\n", encoding="utf-8")
    captured: dict[str, str] = {}
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: _recipe_pool(captured)))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["recipe", "run", "pr-review", "--input", str(tmp_path / ".env")]) == 3
    assert "credential" in capsys.readouterr().err
    link = tmp_path / "notes.txt"
    link.symlink_to(tmp_path / "keys" / "server.pem")
    assert main(["recipe", "run", "pr-review", "--input", str(link)]) == 3
    argv = ["recipe", "run", "metaswarm-worker-review", "summary"]
    assert main([*argv, "--validation-output-file", str(tmp_path / ".env")]) == 3
    assert "credential" in capsys.readouterr().err
    assert captured == {}


def test_explicit_recipe_input_is_size_capped(monkeypatch, tmp_path):
    from freellmpool.recipes import collect_recipe_input

    big = tmp_path / "big.txt"
    big.write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
    recipe = get_recipe("pr-review")

    text, _ = collect_recipe_input(recipe, input_file="big.txt", cwd=tmp_path)
    assert text.endswith("\n<truncated>")
    assert text.count("x") == 1024 * 1024


def test_queued_recipe_skips_credential_validation_output(monkeypatch, tmp_path):
    from freellmpool.artifacts import RunRecordStore
    from freellmpool.cli import main
    from freellmpool.jobs import JobStore, run_pending_jobs

    (tmp_path / ".env").write_text("ENV_MARKER=1\n", encoding="utf-8")
    jobs_path = tmp_path / "jobs.jsonl"
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(jobs_path))
    monkeypatch.chdir(tmp_path)
    for argv in (
        ["--recipe", "pr-review", "--input", ".env"],
        ["--recipe", "metaswarm-worker-review", "summary", "--validation-output-file", ".env"],
    ):
        assert main(["jobs", "add", *argv]) == 0
    captured: dict[str, str] = {}

    outcome = run_pending_jobs(
        JobStore(jobs_path),
        pool_factory=lambda: _recipe_pool(captured),
        record_store=RunRecordStore(tmp_path / "runs.jsonl", reports_dir=tmp_path / "reports"),
    )

    assert len(outcome.failed) == 2
    assert all("credential" in (JobStore(jobs_path).get(job.job_id).last_error or "") for job in outcome.failed)
    assert captured == {}


@pytest.mark.parametrize(
    ("recipe", "flag"), [("launch-copy-critic", "--input"), ("repo-summary", "--path")]
)
def test_recipe_file_selection_never_consumes_stdin(
    recipe, flag, tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    source = tmp_path / "draft.txt"
    source.write_text("specific draft", encoding="utf-8")

    class FakePool:
        def ask(self, prompt, **kwargs):
            assert "specific draft" in prompt
            return Reply(text="checked", provider_id="fake", model="reviewer", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: pytest.fail("read unused pipe"))
    assert main(["recipe", "run", recipe, flag, str(source)]) == 0
    assert capsys.readouterr().out.strip() == "checked"


@pytest.mark.parametrize("field", ["input", "validation_output"])
def test_whitespace_does_not_satisfy_required_recipe_variables(field):
    recipe = get_recipe("metaswarm-worker-review")
    values = {"input": "draft", "validation_output": "passed"}
    values[field] = " \t\n"
    with pytest.raises(MissingRecipeVariableError, match=field):
        render_prompt(recipe, values)


@pytest.mark.parametrize("reason", ["length", "content_filter", None])
def test_partial_recipe_text_keeps_its_notice_separate_in_both_reports(tmp_path, reason):
    from freellmpool.reports import render_html_report, render_markdown_report

    class FakePool:
        def ask(self, *args, **kwargs):
            return Reply("draft", "alpha", "model", {}, finish_reason=reason)

    run = run_recipe(FakePool(), get_recipe("pr-review"), input_text="diff")
    assert run.output == "draft" and run.finish_reason == reason
    store = RunRecordStore(tmp_path / "records.jsonl")
    record = write_recipe_record(run, store=store)
    assert record.output == "draft" and record.metadata.get("finish_reason") == reason
    for render in (render_markdown_report, render_html_report):
        output = render(record)
        assert "draft" in output
        assert ("incomplete" in output) == bool(reason)
        if reason:
            assert reason in output


def test_text_recipe_uses_task_from_role():
    class Reader:
        def ask(self, prompt, **kwargs):
            assert kwargs["task"] == "grounded-reading"
            return Reply(text="ok", provider_id="local", model="reader", raw={})

    recipe = replace(get_recipe("pr-review"), role="grounded-reader")
    assert run_recipe(Reader(), recipe, input_text="proposal").output == "ok"


@pytest.mark.parametrize(
    ("role", "limit", "expected_limit", "task", "temperature"),
    [
        ("grounded-reader", None, 1024, "grounded-reading", 0.0),
        ("critic", None, 512, None, 0.1),
        ("coder", 75, 75, None, 0.0),
    ],
)
def test_panel_recipe_uses_role_defaults_unless_overridden(
    monkeypatch, role, limit, expected_limit, task, temperature
):
    def panel(pool, *, prompt, **kwargs):
        assert kwargs["max_tokens"] == expected_limit
        assert kwargs.get("task") == task
        assert kwargs.get("temperature", 0.0) == temperature
        return PanelResult(
            prompt=prompt,
            answers=(PanelAnswer("local", "a", "local/a", "local", "ok", 1),),
            requested_count=2,
            selected_count=1,
            max_tokens=expected_limit,
        )

    monkeypatch.setattr("freellmpool.recipes.run_panel", panel)
    recipe = replace(get_recipe("second-opinion"), role=role)
    result = run_recipe(object(), recipe, input_text="proposal", opinions=2, max_tokens=limit)
    assert "ok" in result.output


@pytest.mark.parametrize("field", ["--input", "--validation-output-file"])
@pytest.mark.parametrize("encoding", ["cp1252", "utf-16"])
def test_explicit_non_utf8_recipe_files_do_not_dispatch_placeholders(
    tmp_path, monkeypatch, capsys, field, encoding,
):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    source = tmp_path / "draft.txt"
    source.write_bytes("Café".encode(encoding))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    monkeypatch.setattr(Pool, "from_default_config", lambda: pytest.fail("unexpected dispatch"))
    args = ["pr-review"] if field == "--input" else ["metaswarm-worker-review", "draft"]
    assert main(["recipe", "run", *args, field, str(source)]) == 3
    assert "UTF-8" in capsys.readouterr().err


def test_explicit_recipe_input_strips_only_the_file_signature(tmp_path):
    from freellmpool.recipes import read_input_file

    source = tmp_path / "review.txt"
    source.write_text("Café\ufeff", encoding="utf-8-sig")
    assert read_input_file(str(source)) == "Café\ufeff"


def test_utf8_character_split_by_input_cap_is_not_an_encoding_error(tmp_path, monkeypatch):
    from freellmpool import recipes

    source = tmp_path / "review.txt"
    source.write_text("abcd東京", encoding="utf-8")
    monkeypatch.setattr(recipes, "_MAX_PATH_TOTAL_BYTES", 6)
    assert recipes.read_input_file(str(source)) == "abcd\n<truncated>"
