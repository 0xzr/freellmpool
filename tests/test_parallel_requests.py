"""A partial thread-start failure must not drop or duplicate remote work."""

from __future__ import annotations

import threading

import pytest
from helpers import make_post

from freellmpool import benchmark as bench
from freellmpool.models import Model, Provider
from freellmpool.panel import run_panel
from freellmpool.router import Pool
from freellmpool.tokenmax import fan_out, select_targets


@pytest.mark.parametrize("service", ["benchmark", "panel", "tokenmax"])
@pytest.mark.parametrize("available", [0, 1])
def test_each_target_runs_once_when_worker_capacity_runs_out(
    service, available, monkeypatch, quota
):
    names = ["llama", "qwen", "mistral"]
    providers = [
        Provider(
            id=name, label=name, adapter="openai", base_url=f"https://{name}.test/v1",
            auth="none", models=(Model(name),),
        )
        for name in names
    ]
    release = threading.Event()
    start = threading.Thread.start
    created = 0

    def limited_start(thread):
        nonlocal created
        if isinstance(thread, threading.Timer):
            return start(thread)
        if created == available:
            release.set()
            raise RuntimeError("can't start new thread")
        created += 1
        return start(thread)

    send = make_post({})

    def post(*args):
        assert release.wait(timeout=3)
        return send(*args)

    monkeypatch.setattr(threading.Thread, "start", limited_start)
    monkeypatch.setattr(bench, "discover_openai_models", lambda *args, **kwargs: names)
    pool = Pool(providers, quota=quota, env={}, post=post)
    if service == "benchmark":
        rows = bench.benchmark(pool)
        assert len(rows) == 3 and all(row.ok for row in rows)
    elif service == "panel":
        panel = run_panel(pool, prompt="Compare", n=3)
        assert len(panel.successful_answers) == 3
    else:
        messages = [{"role": "user", "content": "Compare"}]
        picks, _ = select_targets(pool, messages)
        ticks = []

        def progress(done, total, label):
            if not available:
                assert len(send.calls) == done
            assert threading.current_thread() is caller
            ticks.append((done, total, label))

        caller = threading.current_thread()
        answers, failed = fan_out(
            pool, messages, picks, max_tokens=16,
            progress=progress,
        )
        assert not failed
        assert [label for label, _text in answers] == [p.name for p in picks]
        assert [done for done, _total, _label in ticks] == [1, 2, 3]
        assert sorted(label for _, _, label in ticks) == sorted(p.name for p in picks)
    assert release.is_set()
    assert sorted(call["body"]["model"] for call in send.calls) == sorted(names)
    assert quota.snapshot() == {f"{name}::{name}": 1 for name in names}


def test_parallel_calls_still_overlap_and_do_not_retry_a_task_error():
    from freellmpool._parallel import ordered_calls

    ready = threading.Barrier(3)
    seen = []

    def run(item):
        ready.wait(timeout=5)
        seen.append(item)
        if item == "bad":
            raise RuntimeError("task error")
        return item

    with pytest.raises(RuntimeError, match="task error"):
        ordered_calls(run, ["good", "bad", "other"], 3)
    assert sorted(seen) == ["bad", "good", "other"]
