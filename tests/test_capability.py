"""Capability scoring + prompt-difficulty for quality-tiered routing."""

from __future__ import annotations

import json

import pytest

from freellmpool import capability as c


def test_normalize_collapses_variants_and_strips_vendor():
    assert c.normalize_model_name("openai/gpt-oss-120b") == "gpt-oss-120b"
    # packaging/variant suffixes drop, so equivalent names collapse to one key
    assert c.normalize_model_name("llama-3.3-70b-versatile") == c.normalize_model_name(
        "llama-3.3-70b-instruct"
    )
    # redundant leading vendor org token is stripped
    assert c.normalize_model_name("Meta-Llama-3.3-70B-Instruct").startswith("llama-3.3-70b")


@pytest.mark.parametrize(
    ("catalog_name", "benchmark_name"),
    [
        ("cloudflare/@cf/moonshotai/kimi-k2.6", "kimi-k2.6"),
        ("huggingface/MiniMaxAI/MiniMax-M3", "minimax-m3"),
        ("nvidia/minimaxai/minimax-m3", "minimax-m3"),
        ("huggingface/XiaomiMiMo/MiMo-V2.5-Pro", "mimo-v2.5-pro"),
        ("nvidia/z-ai/glm-5.2", "glm-5.2"),
        ("morph/morph-glm52-744b", "glm-5.2"),
        ("morph/morph-minimax3-428b", "minimax-m3"),
        ("morph/morph-dsv4flash", "deepseek-v4-flash"),
        ("cloudflare/@cf/moonshotai/kimi-k2.7-code", "kimi-k2.6"),
        ("huggingface/Qwen/Qwen3.6-27B", "qwen3-30b-a3b"),
        ("huggingface/Qwen/Qwen3.6-35B-A3B", "qwen3-30b-a3b"),
    ],
)
def test_normalize_current_provider_vendor_aliases(catalog_name, benchmark_name):
    assert c.normalize_model_name(catalog_name) == c.normalize_model_name(benchmark_name)


def test_bundled_scores_include_current_artificial_analysis_frontier_models():
    scores = c._read_scores(c._BUNDLED_SCORES)
    assert scores["glm-5.2"] > scores["mimo-v2.5-pro"]
    assert scores["minimax-m3"] == scores["deepseek-v4-pro"]
    assert scores["kimi-k2.6"] == scores["minimax-m3"]


def test_current_agent_models_use_researched_capability_tiers():
    table = c.capability_table()
    assert c.model_capability("@cf/moonshotai/kimi-k2.7-code", table) >= 0.95
    assert c.model_capability("Qwen/Qwen3.6-35B-A3B", table) == c.model_capability(
        "Qwen/Qwen3-30B-A3B", table
    )


def test_model_capability_preserves_direct_synced_score_before_alias():
    table = {
        "qwen3.6-35b-a3b": 0.9041,
        "qwen3-30b-a3b": 0.3536,
    }

    assert c.model_capability("Qwen/Qwen3.6-35B-A3B", table) == 0.9041
    assert c.model_capability(
        "Qwen/Qwen3.6-27B", {"qwen3-30b-a3b": 0.3536}
    ) == 0.3536


def test_heuristic_orders_by_size_and_keywords():
    assert c._heuristic_score("llama-3.1-405b") > c._heuristic_score("llama-3.1-8b-instant")
    assert c._heuristic_score("foo-flash") <= 0.40  # downweight keyword
    assert c._heuristic_score("brand-new-unknown") == 0.5  # neutral when nothing parses


def test_prompt_difficulty_easy_below_hard():
    easy = [{"role": "user", "content": "hi"}]
    hard = [
        {
            "role": "user",
            "content": "Debug and refactor this algorithm:\n```python\ndef f():\n  pass\n```\n"
            "Explain step by step why it is slow.",
        }
    ]
    assert c.prompt_difficulty(easy) < c.prompt_difficulty(hard)
    # tool use bumps difficulty
    assert c.prompt_difficulty(easy, tools=[{"type": "function"}]) > c.prompt_difficulty(easy)


def test_fit_penalty_is_asymmetric():
    # a hard prompt: under-powered model penalized far more than an over-powered one
    assert c.fit_penalty(0.4, 0.9) > c.fit_penalty(0.95, 0.9)
    # an easy prompt: a light model beats an over-powered one (rationing)
    assert c.fit_penalty(0.2, 0.1) < c.fit_penalty(0.95, 0.1)
    # an exact match is free
    assert c.fit_penalty(0.5, 0.5) == 0.0


def test_normalize_scores_percentile_rank():
    scores = c.normalize_scores({"a-1b": 1000.0, "b-7b": 1200.0, "c-70b": 1400.0, "d-405b": 1500.0})
    n = c.normalize_model_name
    # percentile rank preserves order; top model near 1.0, bottom near 0.0
    assert scores[n("a-1b")] < scores[n("b-7b")] < scores[n("c-70b")] < scores[n("d-405b")]
    assert scores[n("d-405b")] > 0.8
    assert scores[n("a-1b")] < 0.2


def test_build_table_precedence_and_relaxed_match():
    catalog = ["qwen-3-235b-a22b-instruct-2507", "llama-3.3-70b-versatile"]
    arena = {"Qwen3-235B-A22B": 1400.0, "Llama-3.3-70B-Instruct": 1300.0, "tiny-1b": 1000.0}
    aa = {"Llama 3.3 70B": 60.0}  # AA must win for llama
    table = c.build_capability_table(aa_scores=aa, arena_scores=arena, catalog_names=catalog)
    # qwen matched despite "qwen3" vs "qwen-3" separator difference (core match)
    assert c.normalize_model_name("qwen-3-235b-a22b-instruct-2507") in table
    # AA takes precedence over Arena for the same model
    llama_key = c.normalize_model_name("llama-3.3-70b-versatile")
    assert table[llama_key]["source"] == "aa"


def test_build_table_precedence_aa_arena_aider():
    # AA > Arena > Aider; a model only Aider has still gets covered, tagged "aider".
    catalog = ["frontier-100b", "only-on-aider-70b"]
    aa = {"frontier-100b": 60.0, "other-a": 10.0}
    arena = {"frontier-100b": 1500.0, "other-b": 1000.0}
    aider = {"only-on-aider-70b": 80.0, "other-c": 5.0}
    table = c.build_capability_table(
        aa_scores=aa, arena_scores=arena, aider_scores=aider, catalog_names=catalog
    )
    assert table[c.normalize_model_name("frontier-100b")]["source"] == "aa"  # AA wins
    assert table[c.normalize_model_name("only-on-aider-70b")]["source"] == "aider"


def test_build_table_family_param_approximation():
    # An uncovered variant borrows the same-family, same-size score, tagged approx.
    catalog = ["llama-3.1-nemotron-nano-8b-v1"]
    arena = {"Llama-3.1-8B-Instruct": 1200.0, "GPT-5": 1500.0}
    table = c.build_capability_table(arena_scores=arena, catalog_names=catalog)
    key = c.normalize_model_name("llama-3.1-nemotron-nano-8b-v1")
    assert key in table
    assert table[key]["source"] == "arena~"  # same family (llama) + size (8b)


def test_direct_match_beats_family_param_approximation():
    # A model with an exact name should never be downgraded to an approximation.
    catalog = ["llama-3.1-8b-instruct"]
    arena = {"Llama-3.1-8B-Instruct": 1200.0}
    table = c.build_capability_table(arena_scores=arena, catalog_names=catalog)
    key = c.normalize_model_name("llama-3.1-8b-instruct")
    assert table[key]["source"] == "arena"  # direct, not "arena~"


def test_model_capability_prefers_table_then_heuristic(tmp_path, monkeypatch):
    cap_file = tmp_path / "cap.json"
    cap_file.write_text(
        json.dumps({"scores": {"my-model": {"score": 0.77, "source": "arena"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CAPABILITY_FILE", str(cap_file))
    c._table_cached.cache_clear()
    assert c.model_capability("my-model") == 0.77
    # a model in neither the table nor the bundle falls back to the heuristic neutral
    assert c.model_capability("totally-unknown-zzz") == 0.5


def test_read_scores_clamps_and_rejects_bad_values(tmp_path):
    f = tmp_path / "cap.json"
    f.write_text(
        json.dumps(
            {
                "scores": {
                    "hi": 999,  # clamps to 1.0
                    "lo": -5,  # clamps to 0.0
                    "ok": {"score": 0.4},
                    "nan": float("nan"),
                    "inf": float("inf"),
                    "str": "abc",
                    "none": {"score": None},
                    "flag": True,
                }
            }
        ),
        encoding="utf-8",
    )
    out = c._read_scores(f)
    assert out["hi"] == 1.0 and out["lo"] == 0.0 and out["ok"] == 0.4
    assert all(0.0 <= v <= 1.0 for v in out.values())
    for bad in ("nan", "inf", "str", "none", "flag"):  # non-finite / unparseable dropped
        assert bad not in out


def test_read_scores_rejects_non_dict_payloads(tmp_path):
    for body in ("[1,2,3]", "42", "{not json", '{"scores": [1,2]}'):
        f = tmp_path / "x.json"
        f.write_text(body, encoding="utf-8")
        assert c._read_scores(f) == {}


def test_fetch_aa_scores_refuses_unsafe_url_without_calling_network(monkeypatch):
    import freellmpool.capability as cap

    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("network must not be called for an unsafe AA URL")

    monkeypatch.setattr(cap, "_get_json", boom)
    for bad in (
        "http://artificialanalysis.ai/x",
        "https://evil.example/x",
        "https://evil.artificialanalysis.ai.attacker.com/x",
    ):
        with pytest.raises(ValueError):
            cap.fetch_aa_scores(api_key="secret", url=bad, timeout=1)
    assert called["n"] == 0  # key never sent


@pytest.mark.parametrize("chunk_size", [1, 20, 50, 100])
def test_arena_sync_advances_by_actual_page_size(monkeypatch, chunk_size):
    from urllib.parse import parse_qs, urlparse

    rows = [{"row": {"Model": f"model-{i}", "Arena Score": 1000 + i}} for i in range(125)]

    def page(url, **kwargs):
        start = int(parse_qs(urlparse(url).query)["offset"][0])
        return {"rows": rows[start:start + chunk_size], "num_rows_total": len(rows)}

    monkeypatch.setattr(c, "_get_json", page)
    assert c.fetch_arena_scores() == {f"model-{i}": 1000 + i for i in range(125)}


def test_aider_sync_accepts_list_first_model_and_keeps_best_score(monkeypatch):
    report = """
- model: orchid
  pass_rate_2: 85.0
- model: iris
  pass_rate_2: 72.0
- name: additional run
  model: orchid
  pass_rate_2: 90.5
"""
    monkeypatch.setattr(c, "_get_text", lambda *args, **kwargs: report)
    assert c.fetch_aider_scores() == {"orchid": 90.5, "iris": 72.0}


def test_aider_sync_never_picks_a_rate_from_the_next_record(monkeypatch):
    report = """
- name: first
  model: orchid
- name: missing model
  pass_rate_2: 90
- name: third
  model: iris
  pass_rate_2: 85
"""
    monkeypatch.setattr(c, "_get_text", lambda *args, **kwargs: report)
    assert c.fetch_aider_scores() == {"iris": 85.0}


def test_aider_sync_accepts_score_first_without_crossing_record_boundaries(monkeypatch):
    report = """
- pass_rate_2: 89.5
  model: 'orchid'
- pass_rate_2: 60.25
  model: iris
- pass_rate_2: 99.0
- model: daisy
"""
    monkeypatch.setattr(c, "_get_text", lambda *args, **kwargs: report)
    assert c.fetch_aider_scores() == {"orchid": 89.5, "iris": 60.25}


def test_arena_sync_skips_unscored_rows_and_keeps_finite_numbers(monkeypatch):
    entries = [
        {"row": None},
        {"row": {"Model": "orchid", "Arena Score": True}},
        {"row": {"Model": "iris", "Arena Score": float("nan")}},
        {"row": {"Model": "daisy", "Arena Score": 1250}},
    ]
    monkeypatch.setattr(
        c, "_get_json", lambda *args, **kwargs: {"rows": entries, "num_rows_total": len(entries)},
    )
    assert c.fetch_arena_scores() == {"daisy": 1250.0}


def test_percentile_ignores_missing_and_nonfinite_benchmark_values():
    baseline = {"orchid": 1000, "iris": 1200}
    incomplete = {**baseline, "daisy": float("nan"), "tulip": float("inf"), "lily": False}
    assert c.normalize_scores(incomplete) == c.normalize_scores(baseline)


@pytest.mark.parametrize("case", ["empty", "offline", "partial", "interrupted", "ok"])
def test_cli_capability_sync_preserves_the_last_complete_snapshot(
    tmp_path, monkeypatch, capsys, case,
):
    from pathlib import Path

    from freellmpool.cli import main

    path = tmp_path / "scores.json"
    previous = '{"scores":{"orchid":0.4}}'
    path.write_text(previous, encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CAPABILITY_FILE", str(path))
    monkeypatch.delenv("FREELLMPOOL_AA_API_KEY", raising=False)

    def arena(**kwargs):
        if case == "offline":
            raise TimeoutError("temporarily offline")
        return {} if case == "empty" else {"orchid": 1250.0}

    if case == "partial":
        pages = iter([
            {"rows": [{"row": {"Model": "orchid", "Arena Score": 1200}}], "num_rows_total": 2},
            {"rows": [], "num_rows_total": 2},
        ])
        monkeypatch.setattr(c, "_get_json", lambda *args, **kw: next(pages))
    else:
        monkeypatch.setattr(c, "fetch_arena_scores", arena)
    monkeypatch.setattr(c, "fetch_aider_scores", lambda **_: {})
    monkeypatch.setattr(
        c, "build_capability_table",
        lambda **kw: {"orchid": {"source": "arena", "score": 0.8}} if kw["arena_scores"] else {},
    )
    if case == "interrupted":
        def interrupted(self, target):
            assert target == path
            assert path.read_text(encoding="utf-8") == previous
            raise OSError("update interrupted")

        monkeypatch.setattr(Path, "replace", interrupted)

    result = main(["capability", "sync"])
    printed = capsys.readouterr()
    if case == "ok":
        assert result == 0
        assert c.model_capability("orchid") == 0.8
        assert "Synced" in printed.out
    else:
        assert result != 0
        assert path.read_text(encoding="utf-8") == previous
        assert "capability sync" in printed.err
        assert "Synced" not in printed.out
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("reverse", [False, True])
def test_score_sources_merge_duplicate_raw_models_by_best_value(monkeypatch, reverse):
    raw = [("iris", 22), ("daisy", 12), ("iris", 3)]
    if reverse:
        raw.reverse()
    entries = [{"row": {"Model": name, "Arena Score": value}} for name, value in raw]
    monkeypatch.setattr(
        c, "_get_json", lambda *args, **kwargs: {"rows": entries, "num_rows_total": len(entries)},
    )
    expected = {"iris": 22.0, "daisy": 12.0}
    assert c.fetch_arena_scores() == expected
    rows = [
        {"slug": name, "evaluations": {"artificial_analysis_intelligence_index": value}}
        for name, value in raw
    ]
    monkeypatch.setattr(c, "_get_json", lambda *args, **kwargs: {"data": rows})
    assert c.fetch_aa_scores(api_key="unused") == expected


def test_aa_ingestion_rejects_flags_before_benchmark_precedence(monkeypatch):
    field = "artificial_analysis_intelligence_index"
    rows = [
        {"slug": "iris", "evaluations": {field: False}},
        {"name": "daisy", "evaluations": {field: "12.5"}},
        {"name": "lily", "evaluations": {field: float("nan")}},
        {"name": "  ", "evaluations": {field: 23}},
        {"slug": "tulip", "evaluations": {field: 0}},
    ]
    monkeypatch.setattr(c, "_get_json", lambda *args, **kwargs: rows)
    scores = c.fetch_aa_scores(api_key="unused")
    assert scores == {"daisy": 12.5, "tulip": 0.0}
    table = c.build_capability_table(
        aa_scores=scores, arena_scores={"iris": 1250}, catalog_names=["iris", "daisy", "tulip"],
    )
    assert table["iris"]["source"] == "arena"


def test_locked_bundle_keeps_user_scores_without_poisoning_the_cache(tmp_path, monkeypatch):
    from pathlib import Path

    bundled = tmp_path / "bundled.json"
    bundled.write_text('{"scores": {"first": 0.3, "second": 0.5}}', encoding="utf-8")
    user = tmp_path / "user.json"
    user.write_text('{"scores": {"second": 0.8}}', encoding="utf-8")
    monkeypatch.setattr(c, "_BUNDLED_SCORES", bundled)
    env = {"FREELLMPOOL_CAPABILITY_FILE": str(user)}
    read = Path.read_text

    def locked(path, *args, **kwargs):
        if path == bundled:
            raise OSError("temporarily unavailable")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(Path, "read_text", locked)
        assert c.capability_table(env) == {"second": 0.8}

    scores = c.capability_table(env)
    assert scores == {"first": 0.3, "second": 0.8}
    assert c.capability_table(env) is scores
    with pytest.raises(TypeError):
        scores["third"] = 0.5


def test_score_paths_default_to_the_same_config_as_routing(monkeypatch, tmp_path):
    from freellmpool import task_quality

    config = tmp_path / "settings.toml"
    cap, evidence = tmp_path / "scores.json", tmp_path / "evidence.json"
    config.write_text(
        f"[keys]\nFREELLMPOOL_CAPABILITY_FILE = {json.dumps(str(cap))}\n"
        f"FREELLMPOOL_TASK_EVIDENCE_FILE = {json.dumps(str(evidence))}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.delenv("FREELLMPOOL_CAPABILITY_FILE", raising=False)
    monkeypatch.delenv("FREELLMPOOL_TASK_EVIDENCE_FILE", raising=False)
    assert c.user_capability_path() == cap
    assert task_quality.user_task_evidence_path() == evidence
    other = tmp_path / "override.json"
    monkeypatch.setenv("FREELLMPOOL_CAPABILITY_FILE", str(other))
    assert c.user_capability_path() == other
    assert c.user_capability_path({"FREELLMPOOL_CAPABILITY_FILE": str(cap)}) == cap


def test_capability_commands_use_the_routing_overlay(tmp_path, monkeypatch, capsys):
    from freellmpool import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FREELLMPOOL_CAPABILITY_FILE", raising=False)
    monkeypatch.delenv("FREELLMPOOL_AA_API_KEY", raising=False)
    config, scores = tmp_path / "settings.toml", tmp_path / "scores.json"
    config.write_text(
        f"[keys]\nFREELLMPOOL_CAPABILITY_FILE = {json.dumps(str(scores))}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setattr(c, "fetch_arena_scores", lambda **_: {"orchid": 1250})
    monkeypatch.setattr(c, "fetch_aider_scores", lambda **_: {})
    monkeypatch.setattr(
        c, "build_capability_table",
        lambda **_: {"orchid": {"source": "arena", "score": 0.9}},
    )
    assert cli.main(["capability", "sync"]) == 0
    assert scores.is_file()
    assert c.model_capability("orchid") == 0.9
    capsys.readouterr()
    assert cli.main(["capability", "status"]) == 0
    assert str(scores) in capsys.readouterr().out
