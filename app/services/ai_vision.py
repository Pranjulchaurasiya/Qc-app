"""Vision AI provider. The AI only *looks and reads*; the code in verification.py makes the
Pass/Fail decision against PO data and thresholds, so the rules stay auditable."""
import base64
import io
import json
import logging
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal, Protocol

from PIL import Image

from app.core.config import settings

log = logging.getLogger("qc.ai")

Verdict = Literal["pass", "fail", "unsure"]


@dataclass
class VisionTask:
    check_title: str
    instruction: str                 # what to verify
    frame: bytes                     # live frame from the vendor's video
    reference: bytes | None = None   # approved PPS / sealer image
    context: dict | None = None      # PO values the AI may need (expected size, color name ...)
    frame_label: str | None = None   # caption of `frame` when it is not a vendor capture (e.g. the sample photo)
    reference_label: str | None = None   # caption of `reference` when it is not the approved sample


@dataclass
class AIResult:
    verdict: Verdict
    confidence: float
    observed_text: str
    reason: str
    defects: list[str]
    # root cause on a fail, in the same call (senior: RCA from the first failure, no extra cost)
    cause_category: str = ""
    likely_cause: str = ""
    suggestion: str = ""

    @classmethod
    def unsure(cls, reason: str) -> "AIResult":
        return cls("unsure", 0.0, "", reason, [])


CAUSES = ["production_defect", "wrong_material_or_trim", "label_or_print_error", "measurement_or_reading",
          "camera_or_lighting", "reference_or_po_data", "packing_error", "supplier_issue", "other"]


@dataclass
class FailureContext:
    """What the AI gets to explain a failed check: the rule, PO values and every capture so far."""
    check_title: str
    check_method: str
    expected: str
    observed: str
    reason: str
    attempts: list[dict]          # [{status, observed, reason}] oldest first
    po: dict
    frame: bytes | None = None
    reference: bytes | None = None


@dataclass
class RCAResult:
    cause_category: str
    likely_cause: str
    evidence: str
    vendor_action: str
    qc_action: str
    confidence: float


class VisionProvider(Protocol):
    def analyze(self, task: VisionTask) -> AIResult: ...
    def explain(self, failure: FailureContext) -> RCAResult | None: ...


class MockProvider:
    """No AI configured: every visual check goes to Manual Review. Never fakes a Pass."""

    def analyze(self, task: VisionTask) -> AIResult:
        return AIResult.unsure("AI provider not configured (AI_PROVIDER=mock) - QC must verify manually.")

    def explain(self, failure: FailureContext) -> RCAResult | None:
        return None


_SYSTEM = """You are a garment quality-control inspector reviewing frames from a vendor's live video call.
You compare bulk-production garments with the approved PPS / sealer sample and read labels exactly.
Rules:
- Judge only what is clearly visible. If the image is blurry, cropped, badly lit, or the item is not shown, answer "unsure".
- Never guess label text. Copy text exactly as printed into observed_text; leave it empty if unreadable.
- "fail" only for a clear, visible mismatch or defect; list each defect briefly.
- confidence is your probability (0-1) that the verdict is correct.
- Only when the verdict is "fail": set cause_category, likely_cause (one sentence) and suggestion (what the vendor
  should correct). Otherwise leave all three as empty strings."""

_RCA_SYSTEM = """You are a senior garment quality engineer doing root-cause analysis for a failed QC check.
You get the check rule, the PO values, what was expected and observed, every capture attempt so far and, when
available, the latest photo. Rules:
- Base the cause on the given facts; say what in the facts points to it (evidence). Do not invent measurements.
- Consider camera / lighting / reading errors and wrong reference or PO data, not only production defects.
- vendor_action: one or two concrete steps for the factory. qc_action: what QC should verify before deciding.
- confidence: your probability (0-1) that the cause is right. With one attempt and little evidence, keep it low."""

_RCA_SCHEMA = {
    "type": "object",
    "properties": {
        "cause_category": {"type": "string", "enum": CAUSES},
        "likely_cause": {"type": "string"},
        "evidence": {"type": "string"},
        "vendor_action": {"type": "string"},
        "qc_action": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["cause_category", "likely_cause", "evidence", "vendor_action", "qc_action", "confidence"],
    "additionalProperties": False,
}

_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail", "unsure"]},
        "confidence": {"type": "number"},
        "observed_text": {"type": "string"},
        "defects": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
        "cause_category": {"type": "string", "enum": [""] + CAUSES},
        "likely_cause": {"type": "string"},
        "suggestion": {"type": "string"},
    },
    "required": ["verdict", "confidence", "observed_text", "defects", "reason", "cause_category", "likely_cause",
                 "suggestion"],
    "additionalProperties": False,
}


def _jpeg_b64(data: bytes) -> str:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((1568, 1568))  # larger images cost more tokens without helping
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return base64.standard_b64encode(buf.getvalue()).decode()


# Provider-neutral request content: ("text", str) or ("image", jpeg bytes), in order.
Part = tuple[str, object]


def _task_parts(task: VisionTask) -> list[Part]:
    parts: list[Part] = []
    if task.reference:
        parts += [("text", task.reference_label or "APPROVED REFERENCE (PPS / sealer):"), ("image", task.reference)]
    parts += [("text", task.frame_label or "LIVE FRAME from the vendor's video call:"), ("image", task.frame)]
    prompt = f"Checklist point: {task.check_title}\nTask: {task.instruction}"
    if task.context:
        prompt += f"\nPO data: {json.dumps(task.context)}"
    return parts + [("text", prompt)]


def _failure_parts(failure: FailureContext) -> list[Part]:
    parts: list[Part] = []
    if failure.reference:
        parts += [("text", "APPROVED REFERENCE:"), ("image", failure.reference)]
    if failure.frame:
        parts += [("text", "LATEST CAPTURE:"), ("image", failure.frame)]
    facts = {"check": failure.check_title, "method": failure.check_method, "expected": failure.expected,
             "observed": failure.observed, "system_reason": failure.reason, "attempts": failure.attempts,
             "po": failure.po}
    return parts + [("text", "Failed QC check - find the root cause:\n" + json.dumps(facts, default=str))]


def _clamp(x) -> float:
    return max(0.0, min(1.0, float(x)))


def _to_result(data: dict | str) -> AIResult:
    """Structured answer -> AIResult. Anything malformed becomes "unsure" (QC decides), never a guess."""
    if isinstance(data, str):
        return AIResult.unsure(data)
    try:
        verdict = data["verdict"]
        if verdict not in ("pass", "fail", "unsure"):
            raise ValueError(verdict)
        failed = verdict == "fail"   # root cause only belongs to a fail
        cause = (data.get("cause_category") or "") if failed else ""
        return AIResult(verdict=verdict, confidence=_clamp(data["confidence"]),
                        observed_text=str(data.get("observed_text") or ""), reason=str(data.get("reason") or ""),
                        defects=[str(d) for d in data.get("defects") or []],
                        cause_category=cause if cause in CAUSES else ("other" if cause else ""),
                        likely_cause=str(data.get("likely_cause") or "") if failed else "",
                        suggestion=str(data.get("suggestion") or "") if failed else "")
    except (KeyError, TypeError, ValueError):
        return AIResult.unsure("AI returned an incomplete result - verify manually.")


def _to_rca(data: dict | str) -> RCAResult | None:
    if isinstance(data, str):
        log.warning("root-cause analysis not available: %s", data)
        return None
    try:
        cause = data["cause_category"] if data["cause_category"] in CAUSES else "other"
        return RCAResult(cause, str(data["likely_cause"]), str(data["evidence"]), str(data["vendor_action"]),
                         str(data["qc_action"]), _clamp(data["confidence"]))
    except (KeyError, TypeError, ValueError):
        log.warning("root-cause analysis returned an incomplete result")
        return None


class NotConfiguredProvider:
    """AI provider chosen but no API key: say so on every check instead of failing with an auth error."""

    def __init__(self, provider: str = "claude", key_name: str = "ANTHROPIC_API_KEY") -> None:
        self.message = f"AI_PROVIDER={provider} but {key_name} is not set - QC must verify manually."

    def analyze(self, task: VisionTask) -> AIResult:
        return AIResult.unsure(self.message)

    def explain(self, failure: FailureContext) -> RCAResult | None:
        return None


def _api_key() -> str:
    return settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")


def _gemini_key() -> str:
    return settings.gemini_api_key or os.environ.get("GEMINI_API_KEY", "")


class ClaudeProvider:
    def __init__(self, api_key: str) -> None:
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, timeout=settings.ai_timeout_s,
                                          max_retries=settings.ai_max_retries)

    def analyze(self, task: VisionTask) -> AIResult:
        return _to_result(self._call(_SYSTEM, self._content(_task_parts(task)), _SCHEMA))

    def explain(self, failure: FailureContext) -> RCAResult | None:
        return _to_rca(self._call(_RCA_SYSTEM, self._content(_failure_parts(failure)), _RCA_SCHEMA))

    @staticmethod
    def _content(parts: list[Part]) -> list[dict]:
        return [{"type": "text", "text": v} if k == "text" else
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _jpeg_b64(v)}}
                for k, v in parts]

    def _call(self, system: str, content: list[dict], schema: dict) -> dict | str:
        """One structured Claude call. Returns the parsed JSON, or a short reason it is not available."""
        anthropic = self._anthropic
        try:
            resp = self.client.beta.messages.create(
                model=settings.anthropic_model,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": content}],
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.RateLimitError:
            return "AI rate limited - retry or verify manually."
        except anthropic.APIStatusError as e:
            return f"AI error {e.status_code} - verify manually."
        except anthropic.APITimeoutError:  # subclass of APIConnectionError, so it must come first
            return f"AI did not answer within {settings.ai_timeout_s:g}s - verify manually."
        except anthropic.APIConnectionError:
            return "AI unreachable - verify manually."
        if resp.stop_reason != "end_turn":
            return f"AI stopped early ({resp.stop_reason}) - verify manually."
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if not text:
            return "AI returned no result - verify manually."
        try:
            return json.loads(text)
        except ValueError:
            return "AI returned an unreadable result - verify manually."


def _gemini_schema(schema: dict) -> dict:
    """JSON schema -> Gemini response schema (OpenAPI subset: no additionalProperties; enum values must not be
    empty, so an enum that allows "" becomes plain text - _to_result checks the value)."""
    out = {k: v for k, v in schema.items() if k != "additionalProperties"}
    if "" in out.get("enum", []):
        del out["enum"]
    if "properties" in out:
        out["properties"] = {k: _gemini_schema(v) for k, v in out["properties"].items()}
    if "items" in out:
        out["items"] = _gemini_schema(out["items"])
    return out


class GeminiProvider:
    """Google Gemini over its REST API (httpx, no extra SDK). Same prompts, schema and rules as Claude:
    the AI only looks and reads; verification.py decides."""
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str, client=None) -> None:
        import httpx
        self._httpx = httpx
        self.api_key = api_key
        self.client = client or httpx.Client(timeout=settings.ai_timeout_s)

    def analyze(self, task: VisionTask) -> AIResult:
        return _to_result(self._call(_SYSTEM, _task_parts(task), _SCHEMA))

    def explain(self, failure: FailureContext) -> RCAResult | None:
        return _to_rca(self._call(_RCA_SYSTEM, _failure_parts(failure), _RCA_SCHEMA))

    def _call(self, system: str, parts: list[Part], schema: dict) -> dict | str:
        """One structured Gemini call. Returns the parsed JSON, or a short reason it is not available."""
        httpx = self._httpx
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [
                {"text": v} if k == "text" else {"inlineData": {"mimeType": "image/jpeg", "data": _jpeg_b64(v)}}
                for k, v in parts]}],
            # maxOutputTokens: a runaway answer (seen with gemini-2.5-flash repeating text) stops quickly with
            # MAX_TOKENS -> Manual Review, instead of running into the timeout three times
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _gemini_schema(schema),
                                 "temperature": 0, "maxOutputTokens": settings.gemini_max_output_tokens},
        }
        url = self.URL.format(model=settings.gemini_model)
        headers = {"x-goog-api-key": self.api_key}   # header, never in the URL (URLs end up in logs)
        resp = None
        for attempt in range(settings.ai_max_retries + 1):
            last = attempt == settings.ai_max_retries
            try:
                resp = self.client.post(url, json=body, headers=headers)
            except httpx.TimeoutException:
                if last:
                    return f"AI too slow (no answer within {settings.ai_timeout_s:g}s) - QC to check the photo."
                continue
            except httpx.HTTPError:
                if last:
                    return "AI unreachable - verify manually."
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and not last:
                time.sleep(min(2 ** attempt, 8))
                continue
            break
        if resp.status_code == 429:
            return "AI rate limited - retry or verify manually."
        if resp.status_code != 200:
            log.warning("Gemini error %s: %s", resp.status_code, resp.text[:300])
            return f"AI error {resp.status_code} - verify manually."
        try:
            data = resp.json()
        except ValueError:
            return "AI returned an unreadable result - verify manually."
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            return f"AI refused the image ({block}) - verify manually."
        cand = (data.get("candidates") or [{}])[0]
        if cand.get("finishReason") not in (None, "STOP"):
            return f"AI stopped early ({cand.get('finishReason')}) - verify manually."
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", [])
                       if not p.get("thought"))
        if not text:
            return "AI returned no result - verify manually."
        try:
            out = json.loads(text)
        except ValueError:
            return "AI returned an unreadable result - verify manually."
        return out if isinstance(out, dict) else "AI returned an unreadable result - verify manually."


@lru_cache
def get_provider() -> VisionProvider:
    if settings.ai_provider == "claude":
        key = _api_key()
        if not key:
            log.warning("AI_PROVIDER=claude but ANTHROPIC_API_KEY is not set - all AI checks go to Manual Review")
            return NotConfiguredProvider("claude", "ANTHROPIC_API_KEY")
        return ClaudeProvider(key)
    if settings.ai_provider == "gemini":
        key = _gemini_key()
        if not key:
            log.warning("AI_PROVIDER=gemini but GEMINI_API_KEY is not set - all AI checks go to Manual Review")
            return NotConfiguredProvider("gemini", "GEMINI_API_KEY")
        return GeminiProvider(key)
    return MockProvider()
