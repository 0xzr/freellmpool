"""Pooled audio transcription: catalog, client.transcribe, Pool.transcribe, failover."""

from __future__ import annotations

import json

import pytest

from freellmpool import client as C
from freellmpool.config import configured_transcribers, load_transcribers
from freellmpool.errors import AllProvidersExhausted, NoProvidersConfigured
from freellmpool.models import Model, Provider
from freellmpool.router import Pool


def _transcriber(tid: str, key_env: str) -> Provider:
    return Provider(
        id=tid,
        label=tid,
        adapter="openai",
        base_url=f"https://{tid}.test/v1",
        key_env=key_env,
        models=(Model("whisper-large-v3-turbo"),),
    )


def test_transcriber_catalog_loads():
    cat = load_transcribers()
    ids = [t.id for t in cat]
    assert "groq" in ids and "mistral" in ids
    # Catalog order IS failover/`auto` order (Pool.transcribe iterates the list). Quality-first
    # per the WER smoke test: Mistral Voxtral (most accurate) precedes Groq Whisper.
    assert ids.index("mistral") < ids.index("groq")
    # Keyless OVHcloud Whisper is LAST = the always-available fallback after keyed providers.
    assert ids[-1] == "ovh"
    # Within Groq, whisper-large-v3 precedes -turbo (quality-first).
    groq = next(t for t in cat if t.id == "groq")
    gm = [m.name for m in groq.models]
    assert gm.index("whisper-large-v3") < gm.index("whisper-large-v3-turbo")
    for t in cat:
        assert t.base_url.startswith("https://")
        assert t.models


def test_configured_transcribers_filter():
    cat = load_transcribers()
    got = {t.id for t in configured_transcribers(cat, {"GROQ_API_KEY": "x"})}
    assert got == {"groq", "ovh"}  # groq (keyed) + ovh (keyless); mistral needs its key
    both = {
        t.id for t in configured_transcribers(cat, {"GROQ_API_KEY": "x", "MISTRAL_API_KEY": "y"})
    }
    assert both == {"groq", "mistral", "ovh"}
    # keyless-only: with no keys, only the keyless OVH transcriber is configured.
    assert {t.id for t in configured_transcribers(cat, {})} == {"ovh"}


def test_client_transcribe_shape():
    def post(url, headers, files, data, timeout):
        assert url.endswith("/audio/transcriptions")
        assert files["file"][0] == "a.wav"
        assert files["file"][1] == b"AUDIO"
        assert data["model"] == "whisper-large-v3-turbo"
        assert headers["Authorization"] == "Bearer k"
        return C.HTTPResult(200, {"text": "hello world"}, "")

    t = _transcriber("groq", "GROQ_API_KEY")
    reply = C.transcribe(
        t, "whisper-large-v3-turbo", b"AUDIO", "a.wav", api_key="k", env={}, post=post
    )
    assert reply.text == "hello world"
    assert reply.provider_id == "groq"


def test_client_transcribe_text_format_plain_body():
    def post(url, headers, files, data, timeout):
        # response_format=text → transport returns plain text body
        return C.HTTPResult(200, {"text": "plain transcript"}, "plain transcript")

    t = _transcriber("groq", "GROQ_API_KEY")
    reply = C.transcribe(
        t,
        "whisper-large-v3-turbo",
        b"A",
        "a.wav",
        api_key="k",
        env={},
        response_format="text",
        post=post,
    )
    assert reply.text == "plain transcript"


def test_client_transcribe_empty_text_is_success_not_failover():
    # Silent audio → {"text": ""} on HTTP 200 is a VALID (empty) transcription, not an error.
    # It must return "" rather than raise (which would force needless failover/exhaustion).
    def post(url, headers, files, data, timeout):
        return C.HTTPResult(200, {"text": ""}, "")

    t = _transcriber("groq", "GROQ_API_KEY")
    reply = C.transcribe(t, "whisper-large-v3", b"AUDIO", "a.wav", api_key="k", env={}, post=post)
    assert reply.text == ""
    assert reply.provider_id == "groq"


def test_client_transcribe_no_text_field_raises():
    # A 200 JSON dict with no text field is malformed → retryable error (drives failover),
    # even when the raw response body text is non-empty (must NOT pass raw JSON as a transcript).
    from freellmpool.errors import ProviderHTTPError

    def post(url, headers, files, data, timeout):
        return C.HTTPResult(200, {"unexpected": "shape"}, '{"unexpected":"shape"}')

    t = _transcriber("groq", "GROQ_API_KEY")
    with pytest.raises(ProviderHTTPError):
        C.transcribe(t, "whisper-large-v3", b"AUDIO", "a.wav", api_key="k", env={}, post=post)


def test_pool_transcribe_failover():
    def post(url, headers, files, data, timeout):
        if "alpha.test" in url:
            return C.HTTPResult(429, {"error": {"message": "rl"}}, "")
        return C.HTTPResult(200, {"text": "ok"}, "")

    transcribers = [_transcriber("alpha", "A_KEY"), _transcriber("beta", "B_KEY")]
    pool = Pool(
        [], env={"A_KEY": "a", "B_KEY": "b"}, transcribers=transcribers, transcribe_post=post
    )
    reply = pool.transcribe(b"AUDIO", "a.wav")
    assert reply.provider_id == "beta"  # alpha 429 → failover
    assert reply.text == "ok"


def test_pool_transcribe_skips_disabled_models():
    seen = []

    def post(url, headers, files, data, timeout):
        seen.append(data["model"])
        return C.HTTPResult(200, {"text": "ok"}, "")

    tr = _transcriber("alpha", "A_KEY")
    tr = Provider(**{**tr.__dict__, "models": (Model("retired", enabled=False), Model("working"))})
    reply = Pool(
        [], env={"A_KEY": "a"}, transcribers=[tr], transcribe_post=post
    ).transcribe(b"AUDIO", "a.wav")
    assert reply.model == "working"
    assert seen == ["working"]


def test_pool_transcribe_provider_pin():
    def post(url, headers, files, data, timeout):
        return C.HTTPResult(200, {"text": url}, "")

    transcribers = [_transcriber("alpha", "A_KEY"), _transcriber("beta", "B_KEY")]
    pool = Pool(
        [], env={"A_KEY": "a", "B_KEY": "b"}, transcribers=transcribers, transcribe_post=post
    )
    reply = pool.transcribe(b"AUDIO", "a.wav", providers=["beta"])
    assert reply.provider_id == "beta"
    assert "beta.test" in reply.text


def test_pool_transcribe_no_transcribers_raises():
    pool = Pool([], env={}, transcribers=[])
    with pytest.raises(NoProvidersConfigured):
        pool.transcribe(b"AUDIO", "a.wav")


def test_pool_transcribe_all_models_disabled_raises_no_providers():
    tr = _transcriber("alpha", "A_KEY")
    tr = Provider(**{**tr.__dict__, "models": (Model("retired", enabled=False),)})
    pool = Pool([], env={"A_KEY": "a"}, transcribers=[tr])
    with pytest.raises(NoProvidersConfigured):
        pool.transcribe(b"AUDIO", "a.wav")


def test_pool_transcribe_unknown_pin_raises_no_providers():
    # pinning a provider/model that matches nothing must be NoProvidersConfigured (→ 503),
    # not AllProvidersExhausted([]) (→ 502).
    def post(url, headers, files, data, timeout):
        return C.HTTPResult(200, {"text": "ok"}, "")

    pool = Pool(
        [], env={"A_KEY": "a"}, transcribers=[_transcriber("alpha", "A_KEY")], transcribe_post=post
    )
    with pytest.raises(NoProvidersConfigured):
        pool.transcribe(b"AUDIO", "a.wav", providers=["nonexistent"])
    with pytest.raises(NoProvidersConfigured):
        pool.transcribe(b"AUDIO", "a.wav", model="no-such-model")


def test_pool_transcribe_all_fail_raises():
    def post(url, headers, files, data, timeout):
        return C.HTTPResult(500, {}, "")

    pool = Pool(
        [], env={"A_KEY": "a"}, transcribers=[_transcriber("alpha", "A_KEY")], transcribe_post=post
    )
    with pytest.raises(AllProvidersExhausted) as exc_info:
        pool.transcribe(b"AUDIO", "a.wav")
    assert exc_info.value.client_status is None


@pytest.mark.parametrize(
    ("status", "message", "expected_client_status"),
    [
        (400, "bad audio input", 400),
        (402, "You have depleted your monthly included credits", None),
    ],
)
def test_pool_transcribe_classifies_nonretryable_error(
    status, message, expected_client_status
):
    def post(url, headers, files, data, timeout):
        return C.HTTPResult(status, {"error": {"message": message}}, "")

    pool = Pool(
        [],
        env={"A_KEY": "a"},
        transcribers=[_transcriber("alpha", "A_KEY")],
        transcribe_post=post,
    )
    with pytest.raises(AllProvidersExhausted) as exc_info:
        pool.transcribe(b"AUDIO", "a.wav")

    assert exc_info.value.client_status == expected_client_status
    if expected_client_status is not None:
        assert message in (exc_info.value.client_message or "")


def test_pool_transcribe_exact_pin_may_use_a_disabled_row():
    tr = _transcriber("alpha", "A_KEY")
    tr = Provider(**{**tr.__dict__, "models": (Model("paid-only", enabled=False),)})

    def post(url, headers, files, data, timeout):
        return C.HTTPResult(200, {"text": "ok"}, "")

    pool = Pool([], env={"A_KEY": "a"}, transcribers=[tr], transcribe_post=post)
    reply = pool.transcribe(b"AUDIO", "a.wav", model="paid-only", providers=["alpha"])
    assert reply.model == "paid-only"
    with pytest.raises(NoProvidersConfigured):
        pool.transcribe(b"AUDIO", "a.wav", model="paid-only")


def _mock_multipart(monkeypatch, status, content_type, raw):
    import httpx

    def handler(request):
        return httpx.Response(status, headers={"content-type": content_type}, content=raw)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(C, "_client", lambda: client)


@pytest.mark.parametrize(
    ("content_type", "raw", "response_format"),
    [
        ("application/json", b'{"text":"he', "json"),  # truncated JSON
        ("application/json", b'["hello"]', "json"),  # JSON, but not an object
        ("text/html; charset=utf-8", b"<html>sign in</html>", "json"),  # an HTML page
        ("text/plain", b"hello", "json"),  # plain text when JSON was asked for
        ("text/html", b"<html>sign in</html>", "text"),  # HTML is never a transcript
        ("application/problem+json", b'{"title":"quota"}', "text"),  # an error object
        # a problem report is an error even when it carries a "text" member
        ("application/problem+json", b'{"status":429,"title":"Quota exceeded","text":"Try again"}', "json"),
        ("application/problem+json; charset=utf-8", b'{"text":"Try again"}', "verbose_json"),
        ("application/octet-stream", b"\xff\xfe\x00", "text"),  # binary, not text
        ("Application/JSON; charset=utf-8", b'{"error":"x"}', "text"),  # JSON, no text
    ],
)
def test_malformed_transcription_success_is_a_failed_provider(
    monkeypatch, content_type, raw, response_format
):
    from freellmpool.errors import ProviderHTTPError

    _mock_multipart(monkeypatch, 200, content_type, raw)
    t = _transcriber("groq", "GROQ_API_KEY")
    with pytest.raises(ProviderHTTPError) as exc_info:
        C.transcribe(
            t, "whisper-large-v3", b"A", "a.wav", api_key="k", env={},
            response_format=response_format,
        )
    assert exc_info.value.retryable


@pytest.mark.parametrize(
    ("content_type", "raw", "response_format", "expected"),
    [
        ("application/json", b'{"text":"hello"}', "json", "hello"),
        ("application/json", b'{"text":""}', "json", ""),  # silent clip
        ("text/plain; charset=utf-8", b"hello there\n", "text", "hello there"),
        ("text/vtt", b"WEBVTT\n\n00:00.000 --> 00:01.000\nhi", "vtt", "WEBVTT"),
        ("application/json", b'{"text":"json anyway"}', "text", "json anyway"),
        ("Application/JSON", b'{"text":"mixed case"}', "json", "mixed case"),
        ("", b"bare server text", "text", "bare server text"),
    ],
)
def test_real_transcription_responses_are_accepted(
    monkeypatch, content_type, raw, response_format, expected
):
    _mock_multipart(monkeypatch, 200, content_type, raw)
    t = _transcriber("groq", "GROQ_API_KEY")
    reply = C.transcribe(
        t, "whisper-large-v3", b"A", "a.wav", api_key="k", env={},
        response_format=response_format,
    )
    assert reply.text.startswith(expected) if expected else reply.text == ""


def test_an_error_problem_report_keeps_its_structured_message(monkeypatch):
    """Only a 200 problem report is kept from becoming a transcript; an error
    status still reads its JSON so the message and type survive in full."""
    from freellmpool.errors import ProviderHTTPError

    message = "x" * 300 + " daily quota exhausted"
    raw = json.dumps(
        {"title": "Payment required", "error": {"message": message, "type": "insufficient_quota"}}
    ).encode()
    _mock_multipart(monkeypatch, 402, "application/problem+json", raw)
    t = _transcriber("groq", "GROQ_API_KEY")
    with pytest.raises(ProviderHTTPError) as exc_info:
        C.transcribe(t, "whisper-large-v3", b"A", "a.wav", api_key="k", env={}, response_format="json")
    assert exc_info.value.status == 402
    assert message in str(exc_info.value)
    assert exc_info.value.error_type == "insufficient_quota"


@pytest.mark.parametrize(("usage", "expected"), [
    ({"type": "tokens", "input_tokens": 17, "output_tokens": 5, "total_tokens": 22}, (17, 5)),
    ({"type": "tokens", "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, (0, 0)),
    ({"type": "duration", "seconds": 12.5}, (None, None)),
    ({"prompt_tokens": "7", "completion_tokens": 1}, (7, 1)),
    ({"type": "tokens", "input_tokens": -1, "output_tokens": True}, (None, None)),
])
def test_transcription_token_usage_reaches_reply_and_stats(tmp_path, usage, expected):
    from freellmpool.quota import QuotaStore
    from freellmpool.stats import StatsStore

    def post(*args):
        return C.HTTPResult(200, {"text": "hello", "usage": usage}, "")

    path = tmp_path / "lifetime.json"
    pool = Pool(
        [],
        env={"A_KEY": "a"},
        transcribers=[_transcriber("alpha", "A_KEY")],
        transcribe_post=post,
        quota=QuotaStore(tmp_path / "daily.json"),
        stats_store=StatsStore(path),
    )
    reply = pool.transcribe(b"sample", "audio.wav")
    assert reply.text == "hello"
    for snap in (pool.stats_snapshot(), StatsStore(path).snapshot()):
        assert snap["requests"] == 1
        assert snap["prompt_tokens"] == (expected[0] or 0)
        assert snap["completion_tokens"] == (expected[1] or 0)
    assert (reply.prompt_tokens, reply.completion_tokens) == expected


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("seconds", [0, 0.75])
def test_transcription_reports_measured_duration_without_provider_extras(verbose, seconds):
    from freellmpool.models import TranscribeReply
    from freellmpool.proxy import _to_transcription_response

    usage = {"type": "duration", "seconds": seconds, "extra": "ignored"}
    reply = TranscribeReply("hello", "audio", "small", {"usage": usage})
    assert _to_transcription_response(reply, verbose=verbose)["usage"] == {
        "type": "duration", "seconds": seconds,
    }


def test_transcription_reports_only_the_documented_token_details():
    from freellmpool.models import TranscribeReply
    from freellmpool.proxy import _to_transcription_response

    usage = {
        "type": "tokens", "input_tokens": 17, "output_tokens": 5, "total_tokens": 22,
        "input_token_details": {"audio_tokens": 16, "text_tokens": 1},
    }
    raw = {**usage, "extra": "ignored", "input_token_details": {
        **usage["input_token_details"], "other_count": 3,
    }}
    reply = TranscribeReply("hello", "audio", "small", {"usage": raw})
    assert _to_transcription_response(reply)["usage"] == usage
    # The verbose schema supports duration usage only.
    assert "usage" not in _to_transcription_response(reply, verbose=True)
    assert reply.raw["usage"] == raw


@pytest.mark.parametrize("usage", [
    None,
    {"type": "other"},
    {"type": "duration", "seconds": -1},
    {"type": "duration", "seconds": float("inf")},
    {"type": "duration", "seconds": True},
    {"type": "tokens", "input_tokens": 1},
    {"type": "tokens", "input_tokens": 1, "output_tokens": False, "total_tokens": 1},
])
def test_transcription_omits_invalid_optional_usage(usage):
    from freellmpool.models import TranscribeReply
    from freellmpool.proxy import _to_transcription_response

    reply = TranscribeReply("hello", "audio", "small", {"usage": usage})
    payload = _to_transcription_response(reply)
    assert payload["text"] == "hello"
    assert "usage" not in payload
