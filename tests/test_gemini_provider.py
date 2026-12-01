"""Gemini provider (AI_PROVIDER=gemini) with a fake HTTP client - no call to Google is made."""
import json

import httpx
import pytest
from conftest import textured_jpeg

from app.core.config import settings
from app.services import ai_vision
from app.services.ai_vision import FailureContext, GeminiProvider, VisionTask


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def answer(payload, finish="STOP", status=200):
    body = {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}, "finishReason": finish}]}
    return httpx.Response(status, json=body)


GOOD = {"verdict": "pass", "confidence": 0.93, "observed_text": "ALMOND BROWN", "defects": [], "reason": "Matches",
        "cause_category": "", "likely_cause": "", "suggestion": ""}


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(settings, "ai_max_retries", 1)
    monkeypatch.setattr(ai_vision.time, "sleep", lambda s: None)


def task(reference=False):
    return VisionTask("Barcode color name vs PO color name", "Read the color name", textured_jpeg(),
                      reference=textured_jpeg(seed=1) if reference else None, context={"color_name": "ALMOND BROWN"})


def test_reads_structured_answer_and_sends_images_and_schema():
    client = FakeClient(answer(GOOD))
    r = GeminiProvider("test-key", client).analyze(task(reference=True))
    assert (r.verdict, r.confidence, r.observed_text) == ("pass", 0.93, "ALMOND BROWN")
    call = client.calls[0]
    assert call["headers"] == {"x-goog-api-key": "test-key"} and "test-key" not in call["url"]   # key never in URL
    assert call["url"].endswith(f"/models/{settings.gemini_model}:generateContent")
    parts = call["json"]["contents"][0]["parts"]
    assert sum("inlineData" in p for p in parts) == 2                      # reference + live frame
    assert "ALMOND BROWN" in parts[-1]["text"]                              # PO data in the prompt
    cfg = call["json"]["generationConfig"]
    assert cfg["responseMimeType"] == "application/json" and "additionalProperties" not in json.dumps(cfg)
    assert cfg["maxOutputTokens"] == settings.gemini_max_output_tokens   # runaway answers are cut off


def test_fail_carries_root_cause_and_unknown_cause_becomes_other():
    client = FakeClient(answer({**GOOD, "verdict": "fail", "cause_category": "made_up", "likely_cause": "Wrong tag"}))
    r = GeminiProvider("k", client).analyze(task())
    assert r.verdict == "fail" and r.cause_category == "other" and r.likely_cause == "Wrong tag"


@pytest.mark.parametrize("response, reason", [
    (httpx.Response(400, json={"error": {"message": "bad"}}), "AI error 400"),
    (httpx.Response(403, json={"error": {"message": "key"}}), "AI error 403"),
    (answer(GOOD, finish="SAFETY"), "stopped early (SAFETY)"),
    (answer(GOOD, finish="MAX_TOKENS"), "stopped early (MAX_TOKENS)"),
    (httpx.Response(200, json={"promptFeedback": {"blockReason": "OTHER"}}), "refused the image"),
    (httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "not json"}]}, "finishReason": "STOP"}]}),
     "unreadable"),
    (answer({"verdict": "maybe", "confidence": 1}), "incomplete"),
])
def test_problems_become_unsure_never_a_guess(response, reason):
    r = GeminiProvider("k", FakeClient(response)).analyze(task())
    assert r.verdict == "unsure" and reason in r.reason


def test_retries_rate_limit_then_succeeds():
    client = FakeClient(httpx.Response(429), answer(GOOD))
    assert GeminiProvider("k", client).analyze(task()).verdict == "pass" and len(client.calls) == 2


def test_timeout_and_network_errors_say_so():
    t = GeminiProvider("k", FakeClient(httpx.ReadTimeout("x"), httpx.ReadTimeout("x"))).analyze(task())
    n = GeminiProvider("k", FakeClient(httpx.ConnectError("x"), httpx.ConnectError("x"))).analyze(task())
    assert "did not answer" in t.reason and "unreachable" in n.reason


def test_root_cause_analysis():
    rca = {"cause_category": "label_or_print_error", "likely_cause": "Size L tag on M garment", "evidence": "EAN",
           "vendor_action": "Re-tag", "qc_action": "Check carton", "confidence": 0.7}
    out = GeminiProvider("k", FakeClient(answer(rca))).explain(
        FailureContext("Barcode", "barcode_match", "84693767", "84693768", "Mismatch", [], {"po": "5100192172"}))
    assert out.cause_category == "label_or_print_error" and out.confidence == 0.7
    assert GeminiProvider("k", FakeClient(httpx.Response(500), httpx.Response(500))).explain(
        FailureContext("B", "m", "e", "o", "r", [], {})) is None


def test_provider_selection(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "gemini")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    ai_vision.get_provider.cache_clear()
    try:
        r = ai_vision.get_provider().analyze(task())
        assert r.verdict == "unsure" and "GEMINI_API_KEY is not set" in r.reason
        monkeypatch.setattr(settings, "gemini_api_key", "k")
        ai_vision.get_provider.cache_clear()
        assert isinstance(ai_vision.get_provider(), GeminiProvider)
    finally:
        ai_vision.get_provider.cache_clear()


def test_schema_has_no_empty_enum_values_and_pass_carries_no_cause():
    """Gemini rejects "" in an enum (seen with the real API, 2026-12-01)."""
    from app.services.ai_vision import _SCHEMA, _gemini_schema
    converted = _gemini_schema(_SCHEMA)
    assert "enum" not in converted["properties"]["cause_category"]
    assert converted["properties"]["verdict"]["enum"] == ["pass", "fail", "unsure"]
    r = GeminiProvider("k", FakeClient(answer({**GOOD, "cause_category": "other", "likely_cause": "x"}))).analyze(task())
    assert r.verdict == "pass" and r.cause_category == "" and r.likely_cause == ""
