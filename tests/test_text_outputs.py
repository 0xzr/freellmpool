"""A valid provider terminal need not contain a usable text answer."""

from __future__ import annotations

import pytest
from helpers import make_post, openai_body

from freellmpool import cli, mcp_server
from freellmpool.artifacts import RunRecordStore
from freellmpool.jobs import JOB_STATUS_FAILED, JobSpec, JobStore, run_pending_jobs
from freellmpool.panel import run_panel
from freellmpool.router import Pool
from freellmpool.tokenmax import fan_out, select_targets


@pytest.fixture
def limited(providers, env, quota):
    body = {
        "choices": [{
            "message": {"role": "assistant", "content": None},
            "finish_reason": "length",
        }],
        "usage": {"prompt_tokens": 8, "completion_tokens": 4},
    }
    post = make_post({"beta.test": (200, body)})
    return Pool(providers[1:2], env=env, quota=quota, post=post)


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_ask_cli_reports_empty_token_limit_instead_of_printing_a_blank_answer(
    limited, monkeypatch, capsys, options,
):
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: limited))
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    assert cli.main(["ask", "Hello", *options]) == 4
    seen = capsys.readouterr()
    assert not seen.out and "token limit" in seen.err


def test_mcp_ask_reports_a_terminal_without_text_as_a_tool_error(limited):
    result = mcp_server._call_tool(limited, {
        "name": "free_llm_ask", "arguments": {"prompt": "Hello"},
    })
    assert result["isError"]
    assert "token limit" in result["content"][0]["text"]


@pytest.mark.parametrize("kind", ["ask", "recipe"])
def test_queued_text_work_cannot_complete_with_an_empty_result(limited, tmp_path, kind):
    jobs = JobStore(tmp_path / "jobs.jsonl")
    payload = {"kind": kind, "prompt": "Describe this change."}
    if kind == "recipe":
        payload["recipe"] = "pr-review"
    job = jobs.add(JobSpec(kind=kind, payload=payload))
    runs = RunRecordStore(tmp_path / "runs.jsonl")
    result = run_pending_jobs(jobs, pool_factory=lambda: limited, record_store=runs)
    assert result.had_failures
    assert jobs.get(job.job_id).status == JOB_STATUS_FAILED
    assert "token limit" in jobs.get(job.job_id).last_error
    assert limited.stats_snapshot()["requests"] == 1
    assert not runs.path.exists()


def test_panel_excludes_empty_answers_and_skips_synthesis(limited):
    result = run_panel(limited, prompt="Hello", n=2, synthesize=True)
    assert not result.successful_answers and result.synthesis is None
    assert len(result.answers) == 1
    assert "token limit" in result.answers[0].error
    assert limited.stats_snapshot()["requests"] == 1
    assert limited.stats_snapshot()["prompt_tokens"] == 8
    assert limited.stats_snapshot()["completion_tokens"] == 4


def test_fan_out_does_not_count_an_empty_incomplete_answer(limited):
    messages = [{"role": "user", "content": "Hello"}]
    picks, _ = select_targets(limited, messages)
    answers, failures = fan_out(limited, messages, picks, max_tokens=8)
    assert answers == [] and failures == ["beta/beta-1"]


@pytest.mark.parametrize(
    ("text", "reason", "error"),
    [
        ("partial answer", "length", None),
        ("This edition is unavailable.", "stop", None),
        ("", "content_filter", "content_filter"),
        ("   ", None, "no text"),
    ],
)
def test_text_only_result_preserves_visible_output_and_explains_empty_results(text, reason, error):
    from freellmpool.models import Reply, text_output_error

    reply = Reply(text, "demo", "model", {}, finish_reason=reason)
    result = text_output_error(reply)
    if error is None:
        assert result is None
    else:
        assert error in result


def test_no_text_during_synthesis_keeps_the_usable_panel_answer(providers, env, quota):
    empty = openai_body("")
    empty["choices"][0]["finish_reason"] = "content_filter"
    answers = iter([openai_body("The first answer."), empty])
    post = make_post({"beta.test": lambda *args: (200, next(answers))})
    pool = Pool(providers[1:2], env=env, quota=quota, post=post)
    result = run_panel(pool, prompt="Hello", n=2, synthesize=True)
    assert [answer.text for answer in result.successful_answers] == ["The first answer."]
    assert result.synthesis is not None and not result.synthesis.ok
    assert "content_filter" in result.synthesis.error
    assert len(post.calls) == 2
