"""The shared TOKENMAX core: target selection, fan-out, progress, throb."""

from __future__ import annotations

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
    import pytest

    pool = _pool(providers, env, quota)
    for bad in ("two", "3", True, 0, -1, 2.5, float("nan"), [2]):
        with pytest.raises(ValueError, match="max_models must be a positive integer"):
            tokenmax.select_targets(pool, MSGS, max_models=bad)
    assert len(tokenmax.select_targets(pool, MSGS, max_models=2.0)[0]) == 2


def test_max_models_field_rejects_explicit_null_but_defaults_when_absent():
    """JSON callers: only an absent field means the default fan-out; null is an error."""
    import pytest

    assert tokenmax.max_models_field({"prompt": "hi"}) is None
    assert tokenmax.max_models_field({"max_models": 3}) == 3
    with pytest.raises(ValueError, match="max_models must be a positive integer, got None"):
        tokenmax.max_models_field({"max_models": None})
