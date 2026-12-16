"""The shared TOKENMAX core: target selection, fan-out, progress, throb."""

from __future__ import annotations

import pytest
from helpers import make_post

from freellmpool import tokenmax
from freellmpool.router import Pool

MSGS = [{"role": "user", "content": "hi"}]


def _pool(providers, env, quota, post=None):
    return Pool(providers, quota=quota, env=env, post=post or make_post({}))


def test_select_targets_defaults_to_all(providers, env, quota):
    pool = _pool(providers, env, quota)
    picks, n_providers = tokenmax.select_targets(pool, MSGS)
    assert len(picks) >= 1
    assert n_providers == len({t.provider.id for t in picks})


def test_select_targets_respects_hard_cap(providers, env, quota, monkeypatch):
    monkeypatch.setattr(tokenmax, "HARD_CAP", 2)
    pool = _pool(providers, env, quota)
    picks, _ = tokenmax.select_targets(pool, MSGS)  # no max_models -> ALL, but capped
    assert len(picks) == 2


def test_select_targets_max_models_lowers(providers, env, quota):
    pool = _pool(providers, env, quota)
    picks, _ = tokenmax.select_targets(pool, MSGS, max_models=1)
    assert len(picks) == 1


def test_select_targets_interleaves_across_providers(providers, env, quota):
    """The first picks should span distinct providers, not pound one provider's list."""
    pool = _pool(providers, env, quota)
    picks, n_providers = tokenmax.select_targets(pool, MSGS)
    if n_providers >= 2:
        assert picks[0].provider.id != picks[1].provider.id


def test_fan_out_collects_answers_and_reports_progress(providers, env, quota):
    pool = _pool(providers, env, quota)
    picks, _ = tokenmax.select_targets(pool, MSGS)
    seen: list[tuple[int, int]] = []
    answered, failed = tokenmax.fan_out(
        pool, MSGS, picks, max_tokens=50, progress=lambda d, t, _l: seen.append((d, t))
    )
    assert answered  # the openai-adapter fakes return "ok"
    assert len(answered) + len(failed) == len(picks)  # every model accounted for
    assert len(seen) == len(picks)  # one progress tick per model (success or failure)
    assert max(done for done, _total in seen) == len(picks)  # final tick reaches the total
    assert all(total == len(picks) for _done, total in seen)


def test_fan_out_surfaces_failures(providers, env, quota):
    # alpha 500s; the swarm keeps going and records it as unavailable, not a crash.
    post = make_post({"alpha.test": (500, {})})
    pool = _pool(providers, env, quota, post=post)
    picks, _ = tokenmax.select_targets(pool, MSGS)
    answered, failed = tokenmax.fan_out(pool, MSGS, picks, max_tokens=50)
    assert any(lbl.startswith("alpha/") for lbl in failed)


def test_rainbow_throb_non_tty_is_plain(capsys):
    # Under capture, stderr isn't a TTY, so the throb prints plain start/done lines
    # (no animation thread, no escape-code spew).
    with tokenmax.RainbowThrob("X"):
        pass
    err = capsys.readouterr().err
    assert "X" in err
    assert "\033[" not in err  # no ANSI color codes when piped


def test_select_targets_rejects_invalid_max_models(providers, env, quota):
    """A supplied but invalid limit must never widen the swarm to the whole pool."""
    pool = _pool(providers, env, quota)
    for bad in ("two", "3", True, 0, -1, 2.5, float("nan"), [2]):
        with pytest.raises(ValueError, match="max_models must be a positive integer"):
            tokenmax.select_targets(pool, MSGS, max_models=bad)
    assert len(tokenmax.select_targets(pool, MSGS, max_models=2.0)[0]) == 2


def test_max_models_field_rejects_explicit_null_but_defaults_when_absent():
    """JSON callers: only an absent field means the default fan-out; null is an error."""
    assert tokenmax.max_models_field({"prompt": "hi"}) is None
    assert tokenmax.max_models_field({"max_models": 3}) == 3
    with pytest.raises(ValueError, match="max_models must be a positive integer, got None"):
        tokenmax.max_models_field({"max_models": None})


def test_closed_progress_output_does_not_lose_completed_answers(providers, env, quota):
    pool = _pool(providers[:2], env, quota)
    picks, _ = tokenmax.select_targets(pool, MSGS, max_models=2)

    def closed(done, total, label):
        raise BrokenPipeError("progress output closed")

    answered, failed = tokenmax.fan_out(pool, MSGS, picks, max_tokens=50, progress=closed)
    assert [name for name, text in answered] == [target.name for target in picks]
    assert failed == []


@pytest.mark.parametrize("failure", ["start", "done", "closed", "missing"])
def test_tokenmax_cli_survives_a_lost_diagnostics_stream(
    providers, env, quota, monkeypatch, capsys, failure,
):
    import io
    import sys

    from freellmpool.cli import main

    class Progress(io.StringIO):
        def write(self, text):
            if failure == "start" or (failure == "done" and "done" in text):
                raise BrokenPipeError("progress consumer exited")
            return super().write(text)

    progress = Progress()
    if failure == "closed":
        progress.close()
    post = make_post({})
    pool = _pool(providers[:1], env, quota, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with monkeypatch.context() as ctx:
        ctx.setattr(sys, "stderr", None if failure == "missing" else progress)
        assert main(["tokenmax", "Hello", "--max-models", "1", "--no-synthesize"]) == 0
    assert len(post.calls) == 1
    assert "1 answered" in capsys.readouterr().out


@pytest.mark.parametrize("disconnected", [False, True])
def test_tokenmax_animation_clears_only_an_open_console(monkeypatch, disconnected):
    import io
    import sys
    import threading

    tick = threading.Event()
    writes = []

    class Console(io.StringIO):
        def isatty(self):
            return True

        def write(self, text):
            writes.append(text)
            tick.set()
            if disconnected:
                raise BrokenPipeError("terminal disconnected")
            return super().write(text)

    with monkeypatch.context() as ctx:
        ctx.setattr(sys, "stderr", Console())
        with tokenmax.RainbowThrob("Progress"):
            assert tick.wait(2)
    assert "Progress" in writes[0]
    if disconnected:
        assert len(writes) == 1
    else:
        assert writes[-1] == "\r\033[K"


def test_partial_results_keep_raw_ids_and_skip_failed_indices(providers):
    from types import SimpleNamespace

    from freellmpool.models import Reply
    from freellmpool.router import Target

    def chat(messages, *, model, providers, **kwargs):
        if model == "first":
            raise ValueError("test unavailable")
        reason = "length" if model == "second" else None
        return Reply("draft", providers[0], model, {}, finish_reason=reason)

    pool = SimpleNamespace(chat=chat)
    picks = [Target(providers[0], name, 0) for name in ("first", "second", "third")]
    finishes = {88: "stale"}
    answered, failed = tokenmax.fan_out(pool, MSGS, picks, max_tokens=150, finish_reasons=finishes)
    prefix = providers[0].id
    assert answered == [(f"{prefix}/second", "draft"), (f"{prefix}/third", "draft")]
    assert failed == [f"{prefix}/first"]
    assert finishes == {0: "length"}
    assert tokenmax.answer_label(answered[0][0], finishes[0]) == f"{prefix}/second · incomplete (length)"
    assert tokenmax.fan_out(pool, MSGS, [], max_tokens=150, finish_reasons=finishes) == ([], [])
    assert not finishes


def test_single_target_sweep_does_not_need_a_worker(providers, env, quota, monkeypatch):
    import threading

    def no_threads(self):
        raise RuntimeError("no worker threads available")

    post = make_post({})
    pool = _pool(providers[:1], env, quota, post=post)
    picks, _ = tokenmax.select_targets(pool, MSGS, max_models=1)
    updates = []
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    answers, failed = tokenmax.fan_out(
        pool, MSGS, picks, max_tokens=32, progress=lambda *args: updates.append(args),
    )
    assert not failed and len(answers) == len(post.calls) == 1
    assert updates == [(1, 1, answers[0][0])]


def test_cli_single_model_without_animation_thread(
    providers, env, quota, monkeypatch, capsys
):
    import io
    import sys
    import threading

    from freellmpool.cli import main

    class Console(io.StringIO):
        def isatty(self):
            return True

    def no_threads(self):
        raise RuntimeError("no worker threads available")

    post = make_post({})
    pool = _pool(providers[:1], env, quota, post=post)
    progress = Console()
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys, "stderr", progress)
    assert main(["tokenmax", "Hello", "--max-models", "1", "--no-synthesize"]) == 0
    assert "1 answered" in capsys.readouterr().out
    assert len(post.calls) == 1 and "done" in progress.getvalue()
