"""Opt-in, loopback-only local OpenAI-compatible runtime discovery."""

from __future__ import annotations

import http.client
import json
import os
import shlex
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from freellmpool.cli import main
from freellmpool.local_runtime import (
    LocalRuntime,
    canonical_loopback_base_url,
    discover_runtime,
    import_runtime,
    remove_runtime,
)


@pytest.mark.parametrize(
    "url",
    (
        "http://localhost:1234/v1",
        "http://127.1:1234/v1",
        "http://2130706433:1234/v1",
        "http://0x7f000001:1234/v1",
        "http://0.0.0.0:1234/v1",
        "http://192.168.1.4:1234/v1",
        "http://169.254.1.2:1234/v1",
        "http://[::ffff:127.0.0.1]:1234/v1",
        "http://user@127.0.0.1:1234/v1",
        "https://127.0.0.1:1234/v1",
        "file:///tmp/models",
    ),
)
def test_local_runtime_rejects_every_noncanonical_or_nonloopback_target(url):
    with pytest.raises(ValueError, match="loopback"):
        canonical_loopback_base_url(url)


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("http://127.0.0.1:1234/v1/", "http://127.0.0.1:1234/v1"),
        ("http://127.99.2.3:8080/v1", "http://127.99.2.3:8080/v1"),
        ("http://[::1]:8080/v1", "http://[::1]:8080/v1"),
    ),
)
def test_local_runtime_accepts_only_canonical_literal_loopback(raw, expected):
    assert canonical_loopback_base_url(raw) == expected


class _Response:
    def __init__(self, payload: bytes, *, server: str = "lm-studio") -> None:
        self.payload = payload
        self.headers = {"Server": server}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, limit: int) -> bytes:
        return self.payload[:limit]


def test_discovery_is_bounded_headerless_get_with_redirects_disabled(monkeypatch):
    from freellmpool import local_runtime

    seen: dict[str, object] = {}

    def open_request(request, timeout):
        seen.update(
            url=request.full_url,
            method=request.get_method(),
            authorization=request.headers.get("Authorization"),
            timeout=timeout,
        )
        return _Response(b'{"data":[{"id":"qwen-local"},{"id":"coder-local"}]}')

    monkeypatch.setattr(local_runtime._NO_REDIRECT_OPENER, "open", open_request)
    result = discover_runtime(
        name="lm_studio",
        base_url="http://127.0.0.1:1234/v1",
        timeout=0.25,
    )

    assert result == LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local", "coder-local"),
    )
    assert seen == {
        "url": "http://127.0.0.1:1234/v1/models",
        "method": "GET",
        "authorization": None,
        "timeout": 0.25,
    }


def test_discovery_opener_ignores_environment_proxies():
    env = dict(os.environ)
    env.update(
        {
            "http_proxy": "http://192.0.2.10:3128",
            "https_proxy": "http://192.0.2.10:3128",
            "HTTP_PROXY": "http://192.0.2.10:3128",
            "HTTPS_PROXY": "http://192.0.2.10:3128",
        }
    )
    env.pop("no_proxy", None)
    env.pop("NO_PROXY", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    check = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import urllib.request; "
                "from freellmpool.local_runtime import _NO_REDIRECT_OPENER; "
                "handlers = [h for h in _NO_REDIRECT_OPENER.handlers "
                "if isinstance(h, urllib.request.ProxyHandler)]; "
                "assert not any(h.proxies for h in handlers), handlers"
            ),
        ],
        check=False,
        capture_output=True,
        env=env,
        text=True,
    )

    assert check.returncode == 0, check.stderr


def test_discovery_rejects_self_oversize_and_unsafe_models(monkeypatch):
    from freellmpool import local_runtime

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: _Response(b'{"data":[]}', server="freellmpool/0.13.0"),
    )
    with pytest.raises(ValueError, match="freellmpool proxy"):
        discover_runtime(name="llama_cpp", base_url="http://127.0.0.1:8080/v1")

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: _Response(b"x" * (1_048_576 + 1)),
    )
    with pytest.raises(ValueError, match="exceeds"):
        discover_runtime(name="lm_studio", base_url="http://127.0.0.1:1234/v1")

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: _Response(b'{"data":[{"id":"bad\\nmodel"}]}'),
    )
    with pytest.raises(ValueError, match="unsafe model"):
        discover_runtime(name="lm_studio", base_url="http://127.0.0.1:1234/v1")


@pytest.mark.parametrize("model", ("$(touch /tmp/freellmpool-pwned)", "`id`"))
def test_discovery_rejects_shell_metacharacters_in_model_ids(monkeypatch, model):
    from freellmpool import local_runtime

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: _Response(
            json.dumps({"data": [{"id": model}]}).encode("utf-8")
        ),
    )

    with pytest.raises(ValueError, match="unsafe model"):
        discover_runtime(name="lm_studio", base_url="http://127.0.0.1:1234/v1")


def test_discovery_sanitizes_malformed_http_protocol_errors(monkeypatch):
    from freellmpool import local_runtime

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(http.client.BadStatusLine("secret")),
    )
    with pytest.raises(ValueError, match="BadStatusLine") as opened:
        discover_runtime(name="lm_studio", base_url="http://127.0.0.1:1234/v1")
    assert "secret" not in str(opened.value)

    class _IncompleteResponse(_Response):
        def read(self, limit: int) -> bytes:
            raise http.client.IncompleteRead(b"secret")

    monkeypatch.setattr(
        local_runtime._NO_REDIRECT_OPENER,
        "open",
        lambda *_args, **_kwargs: _IncompleteResponse(b""),
    )
    with pytest.raises(ValueError, match="IncompleteRead") as read:
        discover_runtime(name="lm_studio", base_url="http://127.0.0.1:1234/v1")
    assert "secret" not in str(read.value)


@pytest.mark.parametrize("model", ("$(touch /tmp/freellmpool-pwned)", "`id`"))
def test_import_rejects_shell_metacharacters_in_model_ids(tmp_path, model):
    path = tmp_path / "providers.toml"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=(model,),
    )

    with pytest.raises(ValueError, match="unsafe local runtime model"):
        import_runtime(runtime, path=path)
    assert not path.exists()


def test_import_is_pin_only_atomic_idempotent_and_reversible(tmp_path, monkeypatch):
    path = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local", "coder-local"),
    )

    assert import_runtime(runtime) == path
    first = path.read_text(encoding="utf-8")
    assert 'id = "local_lm_studio"' in first
    assert 'base_url = "http://127.0.0.1:1234/v1"' in first
    assert "local = true" in first
    assert 'auth = "none"' in first
    assert first.count("auto = false") == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    assert import_runtime(runtime) == path
    assert path.read_text(encoding="utf-8") == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert remove_runtime("local_lm_studio") is True
    assert "local_lm_studio" not in path.read_text(encoding="utf-8")
    assert remove_runtime("local_lm_studio") is False


def test_imported_loopback_provider_loads_without_broad_local_network_opt_in(
    tmp_path, monkeypatch
):
    from freellmpool.config import configured_providers, load_catalog

    path = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    monkeypatch.delenv("FREELLMPOOL_ALLOW_LOCAL_PROVIDERS", raising=False)
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    import_runtime(runtime)
    provider = next(item for item in load_catalog() if item.id == runtime.provider_id)

    assert provider.base_url == runtime.base_url
    assert provider.auth == "none"
    assert provider.models[0].name == "qwen-local"
    assert provider.models[0].auto is False
    assert provider in configured_providers([provider], {})


def test_doctor_accepts_a_managed_loopback_provider_after_import(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))
    runtime = LocalRuntime(
        provider_id="local_ollama",
        label="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        models=("llama-local",),
    )

    import_runtime(runtime)

    assert main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "catalog: ok" in output
    assert "base_url must be https" not in output


def test_import_refuses_to_overwrite_an_unmanaged_provider(tmp_path, monkeypatch):
    path = tmp_path / "providers.toml"
    path.write_text(
        '[[provider]]\nid = "local_lm_studio"\nbase_url = "https://example.test/v1"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    with pytest.raises(ValueError, match="unmanaged provider"):
        import_runtime(runtime)


@pytest.mark.parametrize(
    "catalog",
    (
        "[[provider]]\nid = 'local_lm_studio' # literal string plus comment\n",
        (
            "[[provider]]\nid = 'unrelated'\n"
            "[[provider]]\nid = \"local_lm_studio\" # second array entry\n"
        ),
    ),
)
def test_import_parses_unmanaged_provider_ids_with_quotes_and_comments(
    tmp_path, catalog
):
    path = tmp_path / "providers.toml"
    path.write_text(catalog, encoding="utf-8")
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    with pytest.raises(ValueError, match="unmanaged provider"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == catalog


def test_import_rejects_unmanaged_duplicate_beside_managed_block(tmp_path):
    path = tmp_path / "providers.toml"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    import_runtime(runtime, path=path)
    duplicate = "[[provider]]\nid = 'local_lm_studio' # unmanaged duplicate\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(duplicate)
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="unmanaged provider"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == before


def test_import_fails_closed_on_invalid_existing_toml(tmp_path):
    path = tmp_path / "providers.toml"
    invalid = "[[provider]\nid = 'local_lm_studio'\n"
    path.write_text(invalid, encoding="utf-8")
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    with pytest.raises(ValueError, match="invalid TOML"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == invalid


def test_concurrent_imports_preserve_both_catalog_updates(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    first = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    second = LocalRuntime(
        provider_id="local_ollama",
        label="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        models=("llama-local",),
    )
    barrier = threading.Barrier(2)
    original_render = local_runtime._render

    def synchronized_render(runtime):
        rendered = original_render(runtime)
        barrier.wait(timeout=5)
        return rendered

    monkeypatch.setattr(local_runtime, "_render", synchronized_render)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(import_runtime, runtime, path=path)
            for runtime in (first, second)
        ]
        for future in futures:
            assert future.result(timeout=5) == path

    catalog = path.read_text(encoding="utf-8")
    assert 'id = "local_lm_studio"' in catalog
    assert 'id = "local_ollama"' in catalog


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory locking regression")
def test_catalog_lock_replacement_does_not_create_parallel_lock_domain(tmp_path, monkeypatch):
    import fcntl

    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    lock_path = tmp_path / ".providers.toml.lock"
    second_attempted = threading.Event()
    second_contended = threading.Event()
    second_acquired = threading.Event()
    second_thread_id = None
    original_lock_file = local_runtime._lock_file

    def observe_second_lock(fd):
        if threading.get_ident() != second_thread_id:
            original_lock_file(fd)
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            second_contended.set()
            second_attempted.set()
            original_lock_file(fd)
        else:
            second_attempted.set()

    def acquire_replacement_lock():
        nonlocal second_thread_id
        second_thread_id = threading.get_ident()
        with local_runtime._catalog_lock(path):
            second_acquired.set()

    monkeypatch.setattr(local_runtime, "_lock_file", observe_second_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with local_runtime._catalog_lock(path):
            lock_path.rename(tmp_path / ".providers.toml.lock.replaced")
            future = executor.submit(acquire_replacement_lock)
            assert second_attempted.wait(timeout=5)
            assert second_contended.is_set()
            assert not second_acquired.is_set()

        assert second_acquired.wait(timeout=5)
        future.result(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory replacement regression")
def test_catalog_parent_replacement_does_not_create_parallel_lock_domain(tmp_path):
    from freellmpool import local_runtime

    root = tmp_path / "root"
    catalog = root / "catalog"
    catalog.mkdir(parents=True)
    path = catalog / "providers.toml"
    moved_catalog = root / "catalog-old"
    second_started = threading.Event()
    second_acquired = threading.Event()

    def acquire_replacement_catalog_lock():
        second_started.set()
        with local_runtime._catalog_lock(path):
            second_acquired.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(ValueError, match="parent directory changed"):
            with local_runtime._catalog_lock(path):
                catalog.rename(moved_catalog)
                catalog.mkdir()
                future = executor.submit(acquire_replacement_catalog_lock)
                assert second_started.wait(timeout=5)
                assert not second_acquired.wait(timeout=0.25)

        assert second_acquired.wait(timeout=5)
        future.result(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX canonical lock regression")
def test_catalog_lock_domain_is_independent_of_runtime_environment(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    runtime_a = tmp_path / "runtime-a"
    runtime_b = tmp_path / "runtime-b"
    runtime_a.mkdir(mode=0o700)
    runtime_b.mkdir(mode=0o700)
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    path = catalog / "providers.toml"
    moved_catalog = tmp_path / "catalog-old"
    started = tmp_path / "child-started"
    entered = tmp_path / "child-entered"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["XDG_RUNTIME_DIR"] = str(runtime_b)
    script = (
        "import pathlib, sys; "
        "from freellmpool.local_runtime import _catalog_lock; "
        "path, started, entered = map(pathlib.Path, sys.argv[1:]); "
        "started.write_text('started'); "
        "ctx = _catalog_lock(path); ctx.__enter__(); "
        "entered.write_text('entered'); ctx.__exit__(None, None, None)"
    )
    process = None
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_a))
    try:
        with pytest.raises(ValueError, match="parent directory changed"):
            with local_runtime._catalog_lock(path):
                catalog.rename(moved_catalog)
                catalog.mkdir()
                process = subprocess.Popen(
                    [sys.executable, "-c", script, str(path), str(started), str(entered)],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for _attempt in range(100):
                    if started.exists():
                        break
                    time.sleep(0.01)
                assert started.exists()
                time.sleep(0.25)
                assert not entered.exists()
    finally:
        if process is not None:
            stdout, stderr = process.communicate(timeout=5)
            assert process.returncode == 0, (stdout, stderr)
    assert entered.read_text(encoding="utf-8") == "entered"


@pytest.mark.skipif(os.name == "nt", reason="POSIX local-user lock regression")
def test_unrelated_root_directory_flock_cannot_block_catalog_import(tmp_path):
    ready = tmp_path / "holder-ready"
    path = tmp_path / "providers.toml"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    holder_script = (
        "import fcntl, os, pathlib, sys; "
        "fd = os.open('/', os.O_RDONLY); fcntl.flock(fd, fcntl.LOCK_EX); "
        "pathlib.Path(sys.argv[1]).write_text('ready'); sys.stdin.read()"
    )
    import_script = (
        "import pathlib, sys; "
        "from freellmpool.local_runtime import LocalRuntime, import_runtime; "
        "runtime = LocalRuntime('local_lm_studio', 'LM Studio', "
        "'http://127.0.0.1:1234/v1', ('qwen-local',)); "
        "import_runtime(runtime, path=pathlib.Path(sys.argv[1]))"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(ready)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _attempt in range(100):
            if ready.exists():
                break
            time.sleep(0.01)
        assert ready.exists()
        result = subprocess.run(
            [sys.executable, "-c", import_script, str(path)],
            check=False,
            capture_output=True,
            env=env,
            text=True,
            timeout=2,
        )
        assert result.returncode == 0, result.stderr
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX bounded-lock regression")
def test_catalog_lock_contention_fails_within_a_bounded_interval(monkeypatch):
    from freellmpool import local_runtime

    monkeypatch.setattr(local_runtime, "_LOCK_TIMEOUT", 0.05)
    monkeypatch.setattr(local_runtime, "_LOCK_POLL_INTERVAL", 0.001)

    def contend():
        with local_runtime._stable_catalog_lock():
            pytest.fail("contending lock unexpectedly entered")

    with ThreadPoolExecutor(max_workers=1) as executor:
        with local_runtime._stable_catalog_lock():
            future = executor.submit(contend)
            with pytest.raises(ValueError, match="lock is busy"):
                future.result(timeout=1)


@pytest.mark.skipif(os.name == "nt", reason="POSIX private-lock regression")
def test_readable_home_fallback_uses_private_file_not_directory_lock(tmp_path, monkeypatch):
    import fcntl

    from freellmpool import local_runtime

    home = tmp_path / "home"
    home.mkdir(mode=0o755)
    home.chmod(0o755)
    monkeypatch.setattr(local_runtime, "_canonical_lock_directory", lambda _path=None: home)
    directory_fd = os.open(home, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        with local_runtime._stable_catalog_lock():
            pass
    finally:
        fcntl.flock(directory_fd, fcntl.LOCK_UN)
        os.close(directory_fd)

    lock_path = home / ".freellmpool-catalog.lock"
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX file-lock regression")
def test_private_runtime_uses_writable_file_when_directory_flock_is_rejected(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    monkeypatch.setattr(local_runtime, "_canonical_lock_directory", lambda _path=None: runtime)
    original_lock = local_runtime._lock_file

    def reject_directory_lock(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("exclusive directory flock requires a writable fd")
        original_lock(fd)

    monkeypatch.setattr(local_runtime, "_lock_file", reject_directory_lock)

    path = tmp_path / "providers.toml"
    local_model = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    assert import_runtime(local_model, path=path) == path
    assert remove_runtime(local_model.provider_id, path=path) is True
    assert stat.S_IMODE((runtime / ".freellmpool-catalog.lock").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX numeric-uid fallback regression")
def test_passwdless_numeric_uid_uses_private_catalog_ancestor(tmp_path, monkeypatch):
    import pwd

    from freellmpool import local_runtime

    missing_runtime = tmp_path / "missing-runtime"
    fallback = tmp_path / "numeric-fallback"
    fallback.mkdir(mode=0o700)
    catalog = fallback / "providers.toml"
    monkeypatch.setattr(local_runtime, "_runtime_lock_directory", lambda _uid: missing_runtime)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda _uid: (_ for _ in ()).throw(KeyError("passwd entry missing")),
    )

    chosen = local_runtime._canonical_lock_directory(catalog)
    assert chosen in catalog.parents
    assert chosen.stat().st_uid == os.geteuid()
    with local_runtime._stable_catalog_lock(catalog):
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX dirfd replacement regression")
def test_import_fails_closed_if_catalog_parent_is_replaced_after_read(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    root = tmp_path / "root"
    catalog = root / "catalog"
    catalog.mkdir(parents=True)
    path = catalog / "providers.toml"
    path.write_text("# original catalog\n", encoding="utf-8")
    moved_catalog = root / "catalog-old"
    replacement = "# replacement sentinel\n"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    original_read = local_runtime._read_catalog

    def replace_parent_after_read(access):
        text = original_read(access)
        catalog.rename(moved_catalog)
        catalog.mkdir()
        path.write_text(replacement, encoding="utf-8")
        return text

    monkeypatch.setattr(local_runtime, "_read_catalog", replace_parent_after_read)

    with pytest.raises(ValueError, match="parent directory changed"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == replacement


def test_import_fails_closed_if_catalog_file_is_replaced_after_read(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    path.write_text("# original catalog\n", encoding="utf-8")
    moved_path = tmp_path / "providers-old.toml"
    replacement = "# replacement sentinel\n"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    original_read = local_runtime._read_catalog

    def replace_file_after_read(access):
        text = original_read(access)
        path.rename(moved_path)
        path.write_text(replacement, encoding="utf-8")
        return text

    monkeypatch.setattr(local_runtime, "_read_catalog", replace_file_after_read)

    with pytest.raises(ValueError, match="catalog changed"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == replacement


def test_import_fails_closed_if_missing_catalog_appears_after_read(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    replacement = "# replacement sentinel\n"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    original_read = local_runtime._read_catalog

    def create_file_after_read(access):
        text = original_read(access)
        path.write_text(replacement, encoding="utf-8")
        return text

    monkeypatch.setattr(local_runtime, "_read_catalog", create_file_after_read)

    with pytest.raises(ValueError, match="catalog changed"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == replacement


@pytest.mark.skipif(os.name == "nt", reason="POSIX dirfd replacement regression")
def test_import_fails_closed_if_catalog_parent_is_replaced_at_commit(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    root = tmp_path / "root"
    catalog = root / "catalog"
    catalog.mkdir(parents=True)
    path = catalog / "providers.toml"
    path.write_text("# original catalog\n", encoding="utf-8")
    moved_catalog = root / "catalog-old"
    replacement = "# replacement sentinel\n"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    original_replace = local_runtime.os.replace
    replaced = False

    def replace_parent_before_commit(source, destination, *args, **kwargs):
        nonlocal replaced
        if not replaced:
            catalog.rename(moved_catalog)
            catalog.mkdir()
            path.write_text(replacement, encoding="utf-8")
            replaced = True
        return original_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(local_runtime.os, "replace", replace_parent_before_commit)

    with pytest.raises(ValueError, match="parent directory changed"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == replacement


@pytest.mark.skipif(os.name == "nt", reason="POSIX inode substitution regression")
def test_catalog_lock_fails_closed_on_inode_substitution(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    lock_path = tmp_path / ".providers.toml.lock"
    replaced_path = tmp_path / ".providers.toml.lock.replaced"
    original_lock_file = local_runtime._lock_file
    substituted = False

    def substitute_after_lock(fd):
        nonlocal substituted
        original_lock_file(fd)
        try:
            named_lock = lock_path.lstat()
        except FileNotFoundError:
            return
        if os.path.samestat(os.fstat(fd), named_lock):
            lock_path.rename(replaced_path)
            lock_path.write_text("replacement", encoding="utf-8")
            substituted = True

    monkeypatch.setattr(local_runtime, "_lock_file", substitute_after_lock)

    with pytest.raises(ValueError, match="changed during lock acquisition"):
        with local_runtime._catalog_lock(path):
            pytest.fail("substituted catalog lock must not be admitted")
    assert substituted


def test_import_refuses_existing_final_path_symlink(tmp_path):
    target = tmp_path / "actual.toml"
    target.write_text("sentinel\n", encoding="utf-8")
    path = tmp_path / "providers.toml"
    path.symlink_to(target)
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    with pytest.raises(ValueError, match="symlink"):
        import_runtime(runtime, path=path)
    assert path.is_symlink()
    assert target.read_text(encoding="utf-8") == "sentinel\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFO support")
def test_import_rejects_catalog_fifo_without_blocking(tmp_path):
    path = tmp_path / "providers.toml"
    os.mkfifo(path)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    script = (
        "import pathlib, sys; "
        "from freellmpool.local_runtime import LocalRuntime, import_runtime; "
        "runtime = LocalRuntime('local_lm_studio', 'LM Studio', "
        "'http://127.0.0.1:1234/v1', ('qwen-local',)); "
        "path = pathlib.Path(sys.argv[1]); "
        "\ntry: import_runtime(runtime, path=path)\n"
        "except ValueError: raise SystemExit(0)\n"
        "raise SystemExit(2)"
    )

    result = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        check=False,
        capture_output=True,
        env=env,
        text=True,
        timeout=2,
    )

    assert result.returncode == 0, result.stderr
    assert stat.S_ISFIFO(path.lstat().st_mode)


def test_import_refuses_symlinked_parent_directory(tmp_path):
    actual_parent = tmp_path / "actual"
    actual_parent.mkdir()
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(actual_parent, target_is_directory=True)
    path = linked_parent / "providers.toml"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    with pytest.raises(ValueError, match="parent directory symlink"):
        import_runtime(runtime, path=path)
    assert not (actual_parent / "providers.toml").exists()


def test_windows_311_catalog_mutation_does_not_require_fchmod(tmp_path, monkeypatch):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    monkeypatch.setattr(local_runtime, "_WINDOWS", True)
    monkeypatch.setattr(local_runtime, "_lock_file", lambda _fd: None)
    monkeypatch.setattr(local_runtime, "_unlock_file", lambda _fd: None)
    monkeypatch.setattr(
        local_runtime.os,
        "fchmod",
        lambda *_args: pytest.fail("Windows Python 3.11 has no os.fchmod"),
    )

    assert import_runtime(runtime, path=path) == path
    assert remove_runtime(runtime.provider_id, path=path) is True


def test_cli_discover_is_preview_only_and_import_requires_affirmation(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )
    monkeypatch.setattr("freellmpool.local_runtime.discover_runtime", lambda **_kwargs: runtime)

    assert main(["local", "discover", "--name", "lm_studio", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["provider_id"] == "local_lm_studio"
    assert payload["models"] == ["qwen-local"]
    assert not path.exists()

    assert main(["local", "import", "--name", "lm_studio"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert not path.exists()

    assert main(["local", "import", "--name", "lm_studio", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "pin-only" in out
    assert "freellmpool ask --model local_lm_studio/qwen-local hello" in out
    assert "freellmpool local remove local_lm_studio --yes" in out
    assert path.exists()


@pytest.mark.parametrize("model", ("$(touch /tmp/freellmpool-pwned)", "`id`"))
def test_cli_import_shell_quotes_the_example_command(
    tmp_path, monkeypatch, capsys, model
):
    from freellmpool import local_runtime

    path = tmp_path / "providers.toml"
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=(model,),
    )
    monkeypatch.setattr(local_runtime, "discover_runtime", lambda **_kwargs: runtime)
    monkeypatch.setattr(local_runtime, "import_runtime", lambda _runtime: path)

    assert main(["local", "import", "--name", "lm_studio", "--yes"]) == 0
    output = capsys.readouterr().out
    command = shlex.join(
        [
            "freellmpool",
            "ask",
            "--model",
            f"{runtime.provider_id}/{model}",
            "hello",
        ]
    )
    assert f"  {command}\n" in output


def test_cli_remove_only_managed_local_runtime(tmp_path, monkeypatch, capsys):
    path = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(path))
    runtime = LocalRuntime(
        provider_id="local_ollama",
        label="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        models=("llama-local",),
    )
    import_runtime(runtime)

    assert main(["local", "remove", "local_ollama"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert main(["local", "remove", "local_ollama", "--yes"]) == 0
    assert "Removed local_ollama" in capsys.readouterr().out


def test_cli_import_sanitizes_catalog_filesystem_failures(monkeypatch, capsys):
    from freellmpool import local_runtime

    secret = "sentinel-private-catalog-path"
    runtime = LocalRuntime(
        provider_id="local_ollama",
        label="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        models=("llama-local",),
    )
    monkeypatch.setattr(local_runtime, "discover_runtime", lambda **_kwargs: runtime)

    def _fail_import(_runtime):
        raise PermissionError(secret)

    monkeypatch.setattr(local_runtime, "import_runtime", _fail_import)

    assert main(["local", "import", "--name", "ollama", "--yes"]) == 3
    captured = capsys.readouterr()
    assert "local catalog update failed (PermissionError)" in captured.err
    assert secret not in captured.out + captured.err


def test_cli_remove_sanitizes_catalog_filesystem_failures(monkeypatch, capsys):
    from freellmpool import local_runtime

    secret = "sentinel-private-lock-path"

    def _fail_remove(_provider_id):
        raise OSError(secret)

    monkeypatch.setattr(local_runtime, "remove_runtime", _fail_remove)

    assert main(["local", "remove", "local_ollama", "--yes"]) == 3
    captured = capsys.readouterr()
    assert "local catalog update failed (OSError)" in captured.err
    assert secret not in captured.out + captured.err


@pytest.mark.parametrize(
    "existing",
    (
        "provider = []\n",
        "[provider]\nid = 'other'\nadapter = 'openai'\n",
        "provider = 'nope'\n",
    ),
)
def test_import_refuses_a_catalog_layout_it_cannot_append_to(tmp_path, existing):
    path = tmp_path / "providers.toml"
    path.write_text(existing, encoding="utf-8")
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    with pytest.raises(ValueError, match="refusing import"):
        import_runtime(runtime, path=path)
    assert path.read_text(encoding="utf-8") == existing


def test_import_accepts_a_bom_signed_catalog(tmp_path):
    from freellmpool.config import load_catalog

    path = tmp_path / "providers.toml"
    other = "[[provider]]\nid = 'other'\nadapter = 'openai'\nbase_url = 'https://example.com/v1'\n"
    path.write_text(other, encoding="utf-8-sig")
    runtime = LocalRuntime(
        provider_id="local_lm_studio",
        label="LM Studio",
        base_url="http://127.0.0.1:1234/v1",
        models=("qwen-local",),
    )

    import_runtime(runtime, path=path)

    assert path.read_text(encoding="utf-8").startswith(other)
    assert runtime.provider_id in {p.id for p in load_catalog(path)}
    assert remove_runtime(runtime.provider_id, path=path) is True
    assert path.read_text(encoding="utf-8").strip() == other.strip()
