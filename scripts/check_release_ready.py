#!/usr/bin/env python3
"""Release readiness checks for freellmpool.

By default this validates metadata/count surfaces and then builds, checks, and
fresh-installs the wheel from the current checkout. Use ``--skip-build`` for a
fast CI metadata guard.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir():
    sys.path.insert(0, str(_SRC))
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from catalog_counts import catalog_counts  # noqa: E402
from check_assets import check_assets  # noqa: E402
from check_docs import check_docs  # noqa: E402

from freellmpool._version import __version__  # noqa: E402

# Public commands that WU-001 through WU-011 introduced. This release check makes
# sure the CLI still advertises every surface we document.
_EXPECTED_PUBLIC_COMMANDS = {
    "ask",
    "roles",
    "tokenmax",
    "battle",
    "playground",
    "recipe",
    "jobs",
    "report",
    "cost",
    "providers",
    "models",
    "quota",
    "quota-wise",
    "stats",
    "badge",
    "keys",
    "local",
    "catalog",
    "capability",
    "conformance",
    "capacity",
    "benchmark",
    "doctor",
    "proxy",
    "tailnet",
    "init",
    "profile",
    "mcp",
    "code",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_pyproject(root: Path) -> dict:
    return tomllib.loads(_read(root / "pyproject.toml"))


def metadata_errors(root: Path, *, version: str | None = None) -> list[str]:
    version = version or __version__
    errors: list[str] = []
    pyproject = _load_pyproject(root)
    project = pyproject["project"]
    server = json.loads(_read(root / "server.json"))
    readme = _read(root / "README.md")
    docs_index = _read(root / "docs" / "index.html")
    demo = _read(root / "assets" / "demo.svg")
    changelog = _read(root / "CHANGELOG.md")
    demo_script = _read(root / "scripts" / "demo.sh")
    counts = catalog_counts(root)
    errors.extend(f"generated assets: {error}" for error in check_assets(root))
    errors.extend(f"documentation: {error}" for error in check_docs(root / "docs"))

    def require(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    require(project["version"] == version, f"pyproject version is {project['version']}, not {version}")
    require(__version__ == version, f"package __version__ is {__version__}, not {version}")
    require(server.get("version") == version, "server.json top-level version mismatch")
    package_version = ((server.get("packages") or [{}])[0] or {}).get("version")
    require(package_version == version, "server.json package version mismatch")
    require(f"Latest release: {version}" in docs_index, "docs/index.html latest release mismatch")
    require(
        f'"softwareVersion": "{version}"' in docs_index,
        "docs/index.html JSON-LD softwareVersion mismatch",
    )
    require(
        "installed from current checkout" in demo.lower(),
        "assets/demo.svg current-checkout transcript mismatch",
    )
    require(re.search(rf"^## \[{re.escape(version)}\]", changelog, re.MULTILINE) is not None, "CHANGELOG missing top-level release entry")

    provider_phrase = f"{counts.providers} LLM providers"
    require(provider_phrase in project["description"], "pyproject provider count mismatch")
    require(provider_phrase in server["description"], "server.json provider count mismatch")
    require(provider_phrase in readme, "README provider count mismatch")
    require(f"{counts.providers} cataloged providers" in demo, "demo SVG provider count mismatch")
    require(
        f"{counts.enabled_chat_models} enabled chat routes" in demo,
        "demo SVG enabled route count mismatch",
    )
    require(
        f"{counts.enabled_chat_models} enabled chat routes" in readme,
        "README enabled route bucket mismatch",
    )
    require(
        f"{counts.enabled_chat_models} enabled chat routes" in docs_index,
        "docs/index.html enabled route bucket mismatch",
    )
    require(
        f"{counts.cataloged_chat_models} cataloged" in project["description"],
        "pyproject cataloged model bucket mismatch",
    )
    require(
        f"{counts.cataloged_chat_models} cataloged" in readme,
        "README cataloged model bucket mismatch",
    )
    require(
        f"{counts.cataloged_chat_models} cataloged" in docs_index,
        "docs/index.html cataloged model bucket mismatch",
    )
    require("16 providers, 56 models" not in demo_script, "scripts/demo.sh has stale proxy count")

    # stdlib-first runtime contract: only httpx is a required runtime dependency.
    runtime_deps = project.get("dependencies", [])
    allowed_runtime = ["httpx>=0.27"]
    if runtime_deps != allowed_runtime:
        errors.append(
            "stdlib-first contract: project.dependencies must be exactly "
            f"{allowed_runtime!r}. Add an explicit architecture note before changing."
        )

    errors.extend(_public_command_errors(root))

    return errors


def _public_command_errors(root: Path) -> list[str]:
    """Verify the CLI advertises all the public commands documented for release."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    result = subprocess.run(
        [sys.executable, "-m", "freellmpool", "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        return [f"freellmpool --help failed: {result.stderr.strip()}"]
    choice_block = re.search(r"\{([^}]+)\}", result.stdout)
    if choice_block is None:
        return ["Could not find command choice block in freellmpool --help"]
    commands = {c.strip() for c in choice_block.group(1).split(",")}
    missing = sorted(_EXPECTED_PUBLIC_COMMANDS - commands)
    if missing:
        return [f"CLI is missing documented public commands: {missing}"]
    return []


def _run(cmd: list[str], *, cwd: Path, timeout: float | None = None) -> None:
    # Artifact checks must exercise what they built or installed, never the
    # checkout that a caller's ``PYTHONPATH=src`` points at.
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    subprocess.run(cmd, cwd=cwd, check=True, env=env, timeout=timeout)


def _smoke_installed(venv: Path, version: str) -> None:
    """Check the package installed in ``venv``, from its own directory."""
    py = venv / "bin" / "python"
    check = (
        "import pathlib, freellmpool; "
        f"assert freellmpool.__version__ == {version!r}, freellmpool.__version__; "
        "assert pathlib.Path(freellmpool.__file__).resolve().is_relative_to("
        f"{str(venv.resolve())!r}), freellmpool.__file__; "
        "from freellmpool import client; "
        f"assert 'freellmpool/{version}' in client._USER_AGENT, client._USER_AGENT"
    )
    _run([str(py), "-c", check], cwd=venv.parent)
    _run([str(venv / "bin" / "freellmpool"), "--version"], cwd=venv.parent)


def _prepare_dist_dir(root: Path, requested: Path) -> Path:
    """Resolve a caller-owned artifact directory without removing existing data."""
    repository = root.resolve()
    dist = requested.expanduser().resolve()
    if dist in {repository, *repository.parents}:
        raise ValueError("release output cannot be the repository root or an ancestor")
    if dist.exists():
        if not dist.is_dir() or any(dist.iterdir()):
            raise ValueError("release output directory must be empty")
    else:
        dist.mkdir(parents=True, exist_ok=False)
    return dist


def build_and_smoke(root: Path, *, version: str, dist_dir: Path | None = None) -> None:
    if dist_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="flp-release-ready-")
        dist = Path(tmp.name) / "dist"
    else:
        tmp = None
        dist = _prepare_dist_dir(root, dist_dir)

    # The host toolchain may ship an old pkginfo/twine that rejects modern
    # metadata. Create an isolated checker venv with
    # packaging tools known to support modern metadata.
    checker_tmp = tempfile.TemporaryDirectory(prefix="flp-release-checker-")
    checker = Path(checker_tmp.name) / "venv"
    smoke_tmp = tempfile.TemporaryDirectory(prefix="flp-wheel-smoke-")

    try:
        dist.mkdir(parents=True, exist_ok=True)

        _run([sys.executable, "-m", "venv", str(checker)], cwd=root)
        checker_py = checker / "bin" / "python"
        _run(
            [str(checker_py), "-m", "pip", "install", "--upgrade", "pip==26.2.1"],
            cwd=root,
        )
        _run(
            [
                str(checker_py),
                "-m",
                "pip",
                "install",
                "--upgrade",
                "build==1.5.0",
                "twine==7.0.0",
                "pkginfo==1.12.1.2",
            ],
            cwd=root,
        )

        _run([str(checker_py), "-m", "build", "--outdir", str(dist)], cwd=root)
        _run(
            [
                str(checker_py),
                "-m",
                "twine",
                "check",
                *[str(p) for p in sorted(dist.iterdir())],
            ],
            cwd=root,
        )

        wheels = sorted(dist.glob("*.whl"))
        if not wheels:
            raise RuntimeError("build produced no wheel")

        smoke_dir = Path(smoke_tmp.name)
        venv = smoke_dir / "venv"
        _run([sys.executable, "-m", "venv", str(venv)], cwd=smoke_dir)
        py = venv / "bin" / "python"
        _run(
            [str(py), "-m", "pip", "install", "--upgrade", "pip==26.2.1"],
            cwd=smoke_dir,
        )
        _run([str(py), "-m", "pip", "install", "--no-cache-dir", str(wheels[0])], cwd=smoke_dir)
        _smoke_installed(venv, version)
    finally:
        if tmp is not None:
            tmp.cleanup()
        checker_tmp.cleanup()
        smoke_tmp.cleanup()


# PyPI's JSON API shows a fresh upload a little before the simple index that
# pip reads does, so the smoke first waits for the simple index to list it.
PYPI_INDEX_ATTEMPTS = 12
PYPI_RETRY_SECONDS = 10.0
PYPI_INSTALL_TIMEOUT_SECONDS = 600.0
# Even after the simple index lists a fresh upload, pip can still be served an
# older cached page (0.14.1 and 0.14.2 both failed with "from versions: ...
# 0.14.1" right after the wait passed). That one answer is retried.
PYPI_INSTALL_ATTEMPTS = 18
PYPI_SIMPLE_URL = "https://pypi.org/simple/freellmpool/"


def _simple_index_lists(version: str) -> bool:
    request = urllib.request.Request(
        PYPI_SIMPLE_URL,
        headers={"Accept": "application/vnd.pypi.simple.v1+json", "Cache-Control": "max-age=0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return version in json.load(response).get("versions", [])


def wait_for_simple_index(version: str) -> None:
    """Wait until pip's simple index lists ``version``; network errors count as not yet."""
    for attempt in range(1, PYPI_INDEX_ATTEMPTS + 1):
        try:
            if _simple_index_lists(version):
                return
        except (OSError, ValueError):
            pass
        if attempt < PYPI_INDEX_ATTEMPTS:
            print(
                f"freellmpool {version} is not on PyPI's simple index yet; "
                f"checking again in {PYPI_RETRY_SECONDS:g}s ({attempt}/{PYPI_INDEX_ATTEMPTS})",
                file=sys.stderr,
            )
            time.sleep(PYPI_RETRY_SECONDS)
    raise RuntimeError(
        f"freellmpool {version} is still missing from {PYPI_SIMPLE_URL} "
        f"after {PYPI_INDEX_ATTEMPTS} checks"
    )


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _pip_install(
    cmd: list[str], *, cwd: Path, timeout: float
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    try:
        # cmd is a fixed argument list run without a shell (venv python, pip,
        # freellmpool==<the project's own version>).
        return subprocess.run(  # nosemgrep
            cmd, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )
    except subprocess.TimeoutExpired as exc:
        # Show what pip said before it ran out of time.
        sys.stderr.write(_text(exc.stdout) + _text(exc.stderr))
        raise


def install_from_pypi(py: Path, version: str, *, cwd: Path) -> None:
    """Install ``version`` from PyPI into ``py``'s environment.

    "No matching distribution found for freellmpool==<version>" means pip was
    served an index page that does not list the upload yet, so it is retried.
    Any other failure, including a missing dependency, is real: pip's output is
    shown and the error raised at once. All attempts share one
    ``PYPI_INSTALL_TIMEOUT_SECONDS`` deadline.
    """
    requirement = f"freellmpool=={version}"
    cmd = [str(py), "-m", "pip", "install", "--no-cache-dir", requirement]
    missing = f"No matching distribution found for {requirement}"
    deadline = time.monotonic() + PYPI_INSTALL_TIMEOUT_SECONDS
    for attempt in range(1, PYPI_INSTALL_ATTEMPTS + 1):
        remaining = max(1.0, deadline - time.monotonic())
        result = _pip_install(cmd, cwd=cwd, timeout=remaining)
        if result.returncode == 0:
            return
        output = f"{result.stdout}{result.stderr}"
        last = (
            attempt == PYPI_INSTALL_ATTEMPTS
            or time.monotonic() + PYPI_RETRY_SECONDS >= deadline
        )
        if missing not in output or last:
            sys.stderr.write(output)
            raise subprocess.CalledProcessError(
                result.returncode, cmd, result.stdout, result.stderr
            )
        print(
            f"pip was served an index without freellmpool {version}; checking "
            f"again in {PYPI_RETRY_SECONDS:g}s ({attempt}/{PYPI_INSTALL_ATTEMPTS})",
            file=sys.stderr,
        )
        time.sleep(PYPI_RETRY_SECONDS)


def pypi_smoke(version: str) -> None:
    wait_for_simple_index(version)
    with tempfile.TemporaryDirectory(prefix="flp-pypi-smoke-") as td:
        root = Path(td)
        venv = root / "venv"
        _run([sys.executable, "-m", "venv", str(venv)], cwd=root)
        py = venv / "bin" / "python"
        _run([str(py), "-m", "pip", "install", "--upgrade", "pip"], cwd=root)
        install_from_pypi(py, version, cwd=root)
        _smoke_installed(venv, version)


def docker_smoke(image: str, version: str) -> None:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("docker is not installed")
    _run([docker, "pull", image], cwd=Path.cwd())
    version_check = (
        "import freellmpool; "
        f"assert freellmpool.__version__ == {version!r}, freellmpool.__version__"
    )
    _run(
        [docker, "run", "--rm", "--entrypoint", "python", image, "-c", version_check],
        cwd=Path.cwd(),
    )
    _run([docker, "run", "--rm", image, "--version"], cwd=Path.cwd())
    # Keep this smoke cheap and non-networked inside the container.
    _run(
        [
            docker,
            "run",
            "--rm",
            "-e",
            "FREELLMPOOL_CONFIG_FILE=/tmp/config.toml",
            "-e",
            "FREELLMPOOL_QUOTA_PATH=/tmp/quota.json",
            image,
            "doctor",
        ],
        cwd=Path.cwd(),
    )
    print(f"Docker image {image} smoke passed for {version}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--version", default=__version__)
    parser.add_argument("--skip-build", action="store_true", help="only run metadata checks")
    parser.add_argument("--dist-dir", type=Path, help="where to write build artifacts")
    parser.add_argument("--check-pypi", action="store_true", help="install this version from PyPI")
    parser.add_argument("--check-docker", metavar="IMAGE", help="pull and smoke-test a Docker image")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    errors = metadata_errors(root, version=args.version)
    if errors:
        print("Release readiness failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"Metadata readiness passed for freellmpool {args.version}.")
    if not args.skip_build:
        build_and_smoke(root, version=args.version, dist_dir=args.dist_dir)
        print("Build, twine check, and fresh wheel smoke passed.")
    if args.check_pypi:
        pypi_smoke(args.version)
        print(f"PyPI smoke passed for freellmpool {args.version}.")
    if args.check_docker:
        docker_smoke(args.check_docker, args.version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
