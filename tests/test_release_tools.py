from __future__ import annotations

import importlib.util
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_release_ready_metadata_is_clean():
    release_ready = _load_script("check_release_ready")
    counts = release_ready.catalog_counts(ROOT)

    # The exact provider count is a release-copy tripwire: adding/removing a provider
    # should force a deliberate README/docs/server metadata update.
    assert counts.providers == 24
    assert counts.enabled_chat_models == 120
    assert counts.cataloged_chat_models == 470
    assert release_ready.metadata_errors(ROOT) == []


def test_release_gate_covers_local_runtime_and_conformance_commands():
    release_ready = _load_script("check_release_ready")

    assert {"local", "conformance"} <= release_ready._EXPECTED_PUBLIC_COMMANDS


def test_release_docs_cover_current_offline_local_and_streaming_contracts():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    capacity = (ROOT / "docs" / "CAPACITY.md").read_text(encoding="utf-8")
    integrations = (ROOT / "docs" / "INTEGRATIONS.md").read_text(encoding="utf-8")
    pages = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")

    assert "freellmpool local discover" in readme
    assert "freellmpool local discover" in pages
    assert "freellmpool capacity status --refresh" in readme
    assert "freellmpool capacity status --refresh" in capacity
    assert "by default it does refresh" not in capacity
    assert "incremental text streaming" in integrations
    assert "tool requests stay on the buffered path" in integrations


def test_release_output_dir_rejects_existing_content_without_deleting_it(tmp_path):
    release_ready = _load_script("check_release_ready")
    root = tmp_path / "repo"
    root.mkdir()
    output = tmp_path / "existing-output"
    output.mkdir()
    sentinel = output / "keep.txt"
    sentinel.write_text("user data", encoding="utf-8")

    with pytest.raises(ValueError, match="must be empty"):
        release_ready._prepare_dist_dir(root, output)

    assert sentinel.read_text(encoding="utf-8") == "user data"


def test_release_output_dir_rejects_repository_and_ancestor_paths(tmp_path):
    release_ready = _load_script("check_release_ready")
    root = tmp_path / "repo"
    root.mkdir()

    for unsafe in (root, tmp_path):
        with pytest.raises(ValueError, match="repository root or an ancestor"):
            release_ready._prepare_dist_dir(root, unsafe)


def test_release_output_dir_accepts_new_or_empty_dedicated_directory(tmp_path):
    release_ready = _load_script("check_release_ready")
    root = tmp_path / "repo"
    root.mkdir()
    existing_empty = tmp_path / "existing-empty"
    existing_empty.mkdir()
    new_output = tmp_path / "new-output"

    assert release_ready._prepare_dist_dir(root, existing_empty) == existing_empty.resolve()
    assert release_ready._prepare_dist_dir(root, new_output) == new_output.resolve()
    assert new_output.is_dir()


def test_docker_smoke_checks_exact_version_inside_image(monkeypatch):
    release_ready = _load_script("check_release_ready")
    commands: list[list[str]] = []

    monkeypatch.setattr(release_ready.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        release_ready,
        "_run",
        lambda command, *, cwd: commands.append(command),
    )

    release_ready.docker_smoke("example.invalid/freellmpool:0.12.1", "0.12.1")

    assert call(
        [
            "/usr/bin/docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            "example.invalid/freellmpool:0.12.1",
            "-c",
            "import freellmpool; assert freellmpool.__version__ == '0.12.1', "
            "freellmpool.__version__",
        ]
    ) in [call(command) for command in commands]


def test_public_count_claims_match_catalog():
    result = subprocess.run(
        [sys.executable, "scripts/check-counts"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_count_gate_covers_translations_assets_and_bundled_plugin():
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    surfaces = {relative for relative, _template in namespace["REQUIRED_SURFACES"]}

    assert {
        "README.es.md",
        "assets/demo.svg",
        "assets/social-preview.svg",
        "assets/tokenmax-results.svg",
        "docs/free-alternative-to-openrouter.html",
        "docs/free-claude-api.html",
        "plugins/llm-freellmpool/README.md",
        "plugins/llm-freellmpool/pyproject.toml",
    } <= surfaces


def test_public_count_drift_detects_claim_wrapped_across_lines(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "FAQ.md").write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "wrapped.md").write_text(
        "The catalog has 24 providers and 407\ncataloged chat models. Keyless start follows.\n",
        encoding="utf-8",
    )
    counts = SimpleNamespace(
        providers=24,
        enabled_chat_models=226,
        cataloged_chat_models=410,
    )

    errors = namespace["_check_public_drift"](tmp_path, counts)
    assert any("cataloged model bucket drift" in error for error in errors)


def test_public_count_drift_detects_provider_claim_with_multiple_adjectives(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "FAQ.md").write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "stale.html").write_text(
        "<p>The proxy spans 24 pooled free providers.</p>\n",
        encoding="utf-8",
    )
    counts = SimpleNamespace(
        providers=22,
        enabled_chat_models=177,
        cataloged_chat_models=431,
    )

    errors = namespace["_check_public_drift"](tmp_path, counts)

    assert any("provider count drift: 24 pooled free providers" in error for error in errors)


def test_public_count_drift_is_not_hidden_by_same_sentence_keyless_copy(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "FAQ.md").write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "stale.md").write_text(
        "Current catalog: 24 providers, 225 enabled chat routes, 409 cataloged chat "
        "models; keyless start when available.\n",
        encoding="utf-8",
    )
    counts = SimpleNamespace(
        providers=24,
        enabled_chat_models=226,
        cataloged_chat_models=410,
    )

    errors = namespace["_check_public_drift"](tmp_path, counts)
    assert any("enabled route bucket drift" in error for error in errors)
    assert any("cataloged model bucket drift" in error for error in errors)


def test_first_party_provider_claim_is_not_exempted_by_openrouter_context(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "FAQ.md").write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "free-alternative-to-openrouter.html").write_text(
        "<p>You can point it at OpenRouter's free models as one pooled provider.</p>\n"
        "<h3>Can freellmpool use OpenRouter too?</h3>\n"
        "<p>Yes — OpenRouter is one of the 24 providers freellmpool can pool, "
        "so its free models become part of the failover pool.</p>\n",
        encoding="utf-8",
    )
    counts = SimpleNamespace(
        providers=22,
        enabled_chat_models=177,
        cataloged_chat_models=431,
    )

    errors = namespace["_check_public_drift"](tmp_path, counts)

    assert any("provider count drift: 24 providers" in error for error in errors)


def test_openrouter_external_model_counts_remain_exempt(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts" / "check-counts"))
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / "FAQ.md").write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "comparison.md").write_text(
        "OpenRouter's catalog has 999 enabled chat routes and 999 cataloged models.\n",
        encoding="utf-8",
    )
    counts = SimpleNamespace(
        providers=22,
        enabled_chat_models=177,
        cataloged_chat_models=431,
    )

    assert namespace["_check_public_drift"](tmp_path, counts) == []


def test_proxy_stress_script_tiny_profile():
    stress_proxy = _load_script("stress_proxy")

    assert stress_proxy.run_stress(requests=24, concurrency=4, json_output=True) == 0


def test_wheel_smoke_checks_the_installed_wheel_not_the_checkout(tmp_path, monkeypatch):
    import os

    release_ready = _load_script("check_release_ready")
    root = tmp_path / "repo"
    root.mkdir()
    dist = tmp_path / "dist"
    calls: list[tuple[list[str], Path, dict[str, str]]] = []

    def fake_run(cmd, *, cwd, check, env=None, timeout=None):
        calls.append((cmd, Path(cwd), dict(os.environ if env is None else env)))
        if "--outdir" in cmd:
            (dist / "freellmpool-9.9.9-py3-none-any.whl").write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setenv("PYTHONPATH", str(root / "src"))
    monkeypatch.setattr(release_ready.subprocess, "run", fake_run)

    release_ready.build_and_smoke(root, version="9.9.9", dist_dir=dist)

    assert all("PYTHONPATH" not in env for _cmd, _cwd, env in calls)
    [(check_cmd, check_cwd, _env)] = [call for call in calls if "-c" in call[0]]
    [(_cli_cmd, cli_cwd, _env)] = [call for call in calls if call[0][-1] == "--version"]
    venv = Path(check_cmd[0]).parent.parent
    assert "freellmpool.__file__" in check_cmd[-1]
    assert repr(str(venv.resolve())) in check_cmd[-1]
    for cwd in (check_cwd, cli_cwd):
        assert not cwd.resolve().is_relative_to(root.resolve())



_PIP_MISSING = (
    "ERROR: Could not find a version that satisfies the requirement freellmpool==0.14.0 "
    "(from versions: 0.13.0)\nERROR: No matching distribution found for freellmpool==0.14.0\n"
)


def _scripted_pypi_smoke(
    monkeypatch, release_ready, *, missing_checks: int, install_fails=False, stale_installs=0
):
    """Run pypi_smoke with the index missing the version for ``missing_checks``
    checks and pip served a stale index for ``stale_installs`` installs."""
    checks: list[str] = []
    installs: list[tuple[list[str], float | None]] = []
    sleeps: list[float] = []

    def fake_lists(version):
        checks.append(version)
        if len(checks) == 1 and missing_checks:
            raise OSError("temporary network error")  # counts as "not listed yet"
        return len(checks) > missing_checks

    def fake_pip_install(command, *, cwd, timeout):
        installs.append((command, timeout))
        if len(installs) <= stale_installs:
            return subprocess.CompletedProcess(command, 1, "", _PIP_MISSING)
        if install_fails:
            return subprocess.CompletedProcess(command, 1, "", "ERROR: wheel is broken\n")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(release_ready, "_simple_index_lists", fake_lists)
    monkeypatch.setattr(release_ready, "_run", lambda command, *, cwd, timeout=None: None)
    monkeypatch.setattr(release_ready, "_pip_install", fake_pip_install)
    monkeypatch.setattr(release_ready, "_smoke_installed", lambda venv, version: None)
    monkeypatch.setattr(release_ready.time, "sleep", sleeps.append)
    return checks, installs, sleeps


def test_pypi_smoke_waits_for_the_simple_index_to_list_a_fresh_upload(monkeypatch):
    release_ready = _load_script("check_release_ready")
    checks, installs, sleeps = _scripted_pypi_smoke(monkeypatch, release_ready, missing_checks=2)

    release_ready.pypi_smoke("0.14.0")

    assert checks == ["0.14.0"] * 3
    assert sleeps == [release_ready.PYPI_RETRY_SECONDS] * 2
    [(_command, timeout)] = installs
    assert 0 < timeout <= release_ready.PYPI_INSTALL_TIMEOUT_SECONDS


def test_pypi_smoke_reports_an_install_failure_at_once(monkeypatch, capsys):
    release_ready = _load_script("check_release_ready")
    _, installs, sleeps = _scripted_pypi_smoke(
        monkeypatch, release_ready, missing_checks=0, install_fails=True
    )

    with pytest.raises(subprocess.CalledProcessError):
        release_ready.pypi_smoke("0.14.0")

    assert len(installs) == 1
    assert sleeps == []
    assert "ERROR: wheel is broken" in capsys.readouterr().err


def test_pypi_smoke_retries_while_pip_is_served_a_stale_index(monkeypatch):
    """The simple index listed 0.14.2, then pip was served a page without it:
    "No matching distribution found ... (from versions: ... 0.14.1)"."""
    release_ready = _load_script("check_release_ready")
    checks, installs, sleeps = _scripted_pypi_smoke(
        monkeypatch, release_ready, missing_checks=0, stale_installs=2
    )

    release_ready.pypi_smoke("0.14.0")

    assert checks == ["0.14.0"]
    assert len(installs) == 3
    assert sleeps == [10.0, 10.0]


def test_pypi_smoke_gives_up_when_pip_never_sees_the_version(monkeypatch, capsys):
    release_ready = _load_script("check_release_ready")
    _, installs, sleeps = _scripted_pypi_smoke(
        monkeypatch, release_ready, missing_checks=0, stale_installs=999
    )

    with pytest.raises(subprocess.CalledProcessError):
        release_ready.pypi_smoke("0.14.0")

    assert len(installs) == 18
    assert len(sleeps) == 17
    assert "No matching distribution found" in capsys.readouterr().err


def test_pypi_smoke_does_not_retry_a_missing_dependency(monkeypatch, capsys):
    release_ready = _load_script("check_release_ready")
    _, installs, sleeps = _scripted_pypi_smoke(monkeypatch, release_ready, missing_checks=0)
    missing_dependency = "ERROR: No matching distribution found for httpx>=99\n"
    monkeypatch.setattr(
        release_ready,
        "_pip_install",
        lambda command, *, cwd, timeout: installs.append((command, timeout))
        or subprocess.CompletedProcess(command, 1, "", missing_dependency),
    )

    with pytest.raises(subprocess.CalledProcessError):
        release_ready.pypi_smoke("0.14.0")

    assert len(installs) == 1
    assert sleeps == []
    assert "httpx>=99" in capsys.readouterr().err


def test_pypi_smoke_retries_stop_at_one_shared_deadline(monkeypatch):
    """Every attempt draws on one PYPI_INSTALL_TIMEOUT_SECONDS budget, and no
    retry starts once the budget cannot cover the wait before it."""
    release_ready = _load_script("check_release_ready")
    _, installs, sleeps = _scripted_pypi_smoke(
        monkeypatch, release_ready, missing_checks=0, stale_installs=999
    )
    now = [0.0]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] = release_ready.PYPI_INSTALL_TIMEOUT_SECONDS - 5

    monkeypatch.setattr(
        release_ready, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=fake_sleep)
    )

    with pytest.raises(subprocess.CalledProcessError):
        release_ready.install_from_pypi(Path("python"), "0.14.0", cwd=Path("."))

    assert [timeout for _, timeout in installs] == [
        release_ready.PYPI_INSTALL_TIMEOUT_SECONDS,
        5,
    ]
    assert sleeps == [10.0]


def test_pip_timeout_still_shows_what_pip_printed(monkeypatch, capsys):
    release_ready = _load_script("check_release_ready")

    def slow_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd, kwargs["timeout"], output=b"Collecting freellmpool==0.14.0\n", stderr=b"stalled\n"
        )

    monkeypatch.setattr(release_ready.subprocess, "run", slow_run)

    with pytest.raises(subprocess.TimeoutExpired):
        release_ready._pip_install(["pip"], cwd=Path("."), timeout=1.0)

    err = capsys.readouterr().err
    assert "Collecting freellmpool==0.14.0" in err
    assert "stalled" in err


def test_pypi_smoke_gives_up_when_the_index_never_lists_the_version(monkeypatch):
    release_ready = _load_script("check_release_ready")
    checks, installs, sleeps = _scripted_pypi_smoke(monkeypatch, release_ready, missing_checks=99)

    with pytest.raises(RuntimeError, match="still missing"):
        release_ready.pypi_smoke("0.14.0")

    assert len(checks) == release_ready.PYPI_INDEX_ATTEMPTS
    assert len(sleeps) == release_ready.PYPI_INDEX_ATTEMPTS - 1
    assert installs == []
