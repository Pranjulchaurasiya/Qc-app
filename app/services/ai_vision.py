"""Vision AI provider. The AI only *looks and reads*; the code in verification.py makes the
Pass/Fail decision against PO data and thresholds, so the rules stay auditable."""
import base64
import io
import json
import logging
import os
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


def _image_block(data: bytes) -> dict:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((1568, 1568))  # larger images cost more tokens without helping
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg",
                   "data": base64.standard_b64encode(buf.getvalue()).decode()},
    }


class NotConfiguredProvider:
    """AI_PROVIDER=claude but no API key: say so on every check instead of failing with an auth error."""

    def analyze(self, task: VisionTask) -> AIResult:
        return AIResult.unsure("AI_PROVIDER=claude but ANTHROPIC_API_KEY is not set - QC must verify manually.")

    def explain(self, failure: FailureContext) -> RCAResult | None:
        return None


def _api_key() -> str:
    return settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")


class ClaudeProvider:
    def __init__(self, api_key: str) -> None:
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, timeout=settings.ai_timeout_s,
                                          max_retries=settings.ai_max_retries)

    def analyze(self, task: VisionTask) -> AIResult:
        content: list[dict] = []
        if task.reference:
            content += [{"type": "text", "text": "APPROVED REFERENCE (PPS / sealer):"}, _image_block(task.reference)]
        content += [{"type": "text", "text": "LIVE FRAME from the vendor's video call:"}, _image_block(task.frame)]
        prompt = f"Checklist point: {task.check_title}\nTask: {task.instruction}"
        if task.context:
            prompt += f"\nPO data: {json.dumps(task.context)}"
        content.append({"type": "text", "text": prompt})

        data = self._call(_SYSTEM, content, _SCHEMA)
        if isinstance(data, str):
            return AIResult.unsure(data)
        return AIResult(
            verdict=data["verdict"],
            confidence=max(0.0, min(1.0, float(data["confidence"]))),
            observed_text=data["observed_text"],
            reason=data["reason"],
            defects=data["defects"],
            cause_category=data.get("cause_category", ""),
            likely_cause=data.get("likely_cause", ""),
            suggestion=data.get("suggestion", ""),
        )

    def explain(self, failure: FailureContext) -> RCAResult | None:
        content: list[dict] = []
        if failure.reference:
            content += [{"type": "text", "text": "APPROVED REFERENCE:"}, _image_block(failure.reference)]
        if failure.frame:
            content += [{"type": "text", "text": "LATEST CAPTURE:"}, _image_block(failure.frame)]
        facts = {"check": failure.check_title, "method": failure.check_method, "expected": failure.expected,
                 "observed": failure.observed, "system_reason": failure.reason, "attempts": failure.attempts,
                 "po": failure.po}
        content.append({"type": "text", "text": "Failed QC check - find the root cause:\n" + json.dumps(facts, default=str)})
        data = self._call(_RCA_SYSTEM, content, _RCA_SCHEMA)
        if isinstance(data, str):
            log.warning("root-cause analysis not available: %s", data)
            return None
        return RCAResult(data["cause_category"], data["likely_cause"], data["evidence"], data["vendor_action"],
                         data["qc_action"], max(0.0, min(1.0, float(data["confidence"]))))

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


@lru_cache
def get_provider() -> VisionProvider:
    if settings.ai_provider == "claude":
        key = _api_key()
        if not key:
            log.warning("AI_PROVIDER=claude but ANTHROPIC_API_KEY is not set - all AI checks go to Manual Review")
            return NotConfiguredProvider()
        return ClaudeProvider(key)
    return MockProvider()
