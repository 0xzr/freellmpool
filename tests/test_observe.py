"""Observability: the on_event hook and FREELLMPOOL_LOG handler setup."""

from __future__ import annotations

import asyncio
import logging

import pytest
from helpers import make_post, make_stream_post

from freellmpool import observe
from freellmpool.aio import AsyncPool
from freellmpool.cache import Cache
from freellmpool.observe import configure_logging_from_env, emit, logger
from freellmpool.router import Pool


def test_hook_receives_success_event(providers, env, quota):
    events = []
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), on_event=events.append)
    pool.chat([{"role": "user", "content": "hi"}])
    kinds = [e["event"] for e in events]
    assert "attempt" in kinds
    assert "success" in kinds
    success = next(e for e in events if e["event"] == "success")
    assert "target" in success and "latency_ms" in success


def test_hook_sees_error_and_exhausted(providers, env, quota):
    events = []
    # every provider 500s → failover exhausts
    post = make_post({".test": (500, {"error": "down"})})
    pool = Pool(providers, quota=quota, env=env, post=post, on_event=events.append)
    try:
        pool.chat([{"role": "user", "content": "hi"}], providers=["alpha"])
    except Exception:  # noqa: BLE001
        pass
    kinds = [e["event"] for e in events]
    assert "error" in kinds
    assert "exhausted" in kinds


def test_a_broken_hook_does_not_break_routing(providers, env, quota):
    def boom(_event):
        raise RuntimeError("hook is broken")

    pool = Pool(providers, quota=quota, env=env, post=make_post({}), on_event=boom)
    reply = pool.chat([{"role": "user", "content": "hi"}])
    assert reply.text == "ok"  # completion still succeeds despite the bad hook


def test_cache_events_are_emitted(providers, env, quota, tmp_path):
    events = []
    pool = Pool(
        providers,
        quota=quota,
        env=env,
        post=make_post({}),
        cache=Cache(ttl=60, path=tmp_path / "cache.db"),
        on_event=events.append,
    )
    pool.ask("same")
    pool.ask("same")
    kinds = [event["event"] for event in events]
    assert "cache_miss" in kinds
    assert "cache_store" in kinds
    assert "cache_hit" in kinds


def test_emit_without_hook_is_noop():
    emit(None, "attempt", target="x")  # must not raise


def test_configure_logging_from_env_attaches_one_handler():
    before = list(logger.handlers)
    try:
        assert configure_logging_from_env({"FREELLMPOOL_LOG": "debug"}) is True
        assert logger.level == logging.DEBUG
        n = len([h for h in logger.handlers if getattr(h, "_freellmpool", False)])
        assert n == 1
        # idempotent: calling again doesn't add a second handler
        configure_logging_from_env({"FREELLMPOOL_LOG": "info"})
        n2 = len([h for h in logger.handlers if getattr(h, "_freellmpool", False)])
        assert n2 == 1
        assert configure_logging_from_env({}) is False  # unset → no-op
    finally:
        logger.handlers = before
        logger.setLevel(logging.WARNING)


@pytest.mark.parametrize("call", ["sync", "async", "stream"])
@pytest.mark.parametrize("failure", ["attempt", "success", "event hook raised"])
def test_failed_handler_does_not_change_completion(
    providers, env, quota, monkeypatch, call, failure,
):
    records = []
    events = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())
            if records[-1].startswith(failure):
                raise OSError("diagnostic destination closed")

    capture = logging.Logger("test-diagnostics", logging.DEBUG)
    capture.addHandler(Handler())
    monkeypatch.setattr(observe, "logger", capture)

    def hook(event):
        events.append(event["event"])
        if failure == "event hook raised":
            raise RuntimeError("hook is broken")

    post = make_post({})
    stream = make_stream_post()

    async def apost(*args):
        return post(*args)

    pool = Pool(
        providers[:1], quota=quota, env=env, post=post, stream_post=stream, on_event=hook,
    )
    if call == "sync":
        assert pool.ask("hi").text == "ok"
    elif call == "async":
        assert asyncio.run(AsyncPool(pool, apost=apost).aask("hi")).text == "ok"
    else:
        assert list(pool.stream_chat([{"role": "user", "content": "hi"}]))[1:] == ["ok"]

    assert any(msg.startswith(failure) for msg in records)
    assert events.count("attempt") == events.count("success") == 1
    assert len(post.calls) + len(stream.calls) == 1
    assert pool.metrics.get("alpha/alpha-small").ok == 1


def test_event_levels_and_handler_interrupt(monkeypatch):
    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append((record.levelname, record.getMessage()))
            if record.getMessage().startswith("interrupted"):
                raise KeyboardInterrupt

    capture = logging.Logger("test-levels", logging.INFO)
    capture.addHandler(Handler())
    monkeypatch.setattr(observe, "logger", capture)
    for name in ("attempt", "error", "cooldown", "exhausted", "success"):
        emit(None, name, target="alpha")
    debug = logging.Logger("test-levels-debug", logging.DEBUG)
    debug.addHandler(Handler())
    monkeypatch.setattr(observe, "logger", debug)
    emit(None, "success", target="alpha")
    assert records == [
        ("INFO", "error target=alpha"),
        ("INFO", "cooldown target=alpha"),
        ("INFO", "exhausted target=alpha"),
        ("DEBUG", "success target=alpha"),
    ]
    with pytest.raises(KeyboardInterrupt):
        emit(None, "interrupted")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_read_only_cache_does_not_report_a_successful_write(
    tmp_path, monkeypatch, providers, env, quota, asynchronous,
):
    cache = Cache(ttl=60, path=tmp_path / "cache.db")
    original = cache._conn

    def read_only():
        connection = original()
        connection.execute("PRAGMA query_only = ON")
        return connection

    events = []
    post = make_post({})

    async def apost(*args):
        return post(*args)

    pool = Pool(
        providers[:1], quota=quota, env=env, cache=cache, post=post,
        on_event=lambda event: events.append(event["event"]),
    )
    apool = AsyncPool(pool, apost=apost)

    def ask():
        return asyncio.run(apool.aask("hi")) if asynchronous else pool.ask("hi")

    with monkeypatch.context() as ctx:
        ctx.setattr(cache, "_conn", read_only)
        assert ask().text == "ok"
    assert "cache_store" not in events
    assert events.count("cache_store_failed") == 1
    assert not ask().cached
    assert ask().cached
    assert len(post.calls) == 2
    assert events.count("cache_store") == events.count("cache_hit") == 1
