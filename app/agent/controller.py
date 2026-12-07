"""The agent's brain. Independent of LiveKit so it can be tested with fake frames.

For each pending checklist point:
  1. send the instruction to the call ("Show the barcode sticker close up...")
  2. for scale / tape / GSM / supplier checks, wait for the vendor to type the reading
  3. AGENT_CAPTURE=tap (default): wait until the vendor taps "Capture now", then use the frames around the tap;
     AGENT_CAPTURE=auto: give the vendor a few seconds to position the item, then watch a short window
  4. pick the sharpest, well-lit frame (and every barcode seen in the window)
  5. verify it with the same engine as the REST API and announce the result
  6. if the frame was unusable ("Reshow" / "Unable to read"), ask again (max N attempts)
  7. after "done", keep listening: a tap on a check (goto) redoes it; leave when the inspection is
     submitted / decided or after AGENT_IDLE_AFTER_DONE_S without a tap

Messages exchanged over the LiveKit data channel (topic "qc"), JSON:
  agent -> room : agent_ready | instruction | waiting_for_input | waiting_for_capture | countdown | reshow | result | skipped
                  | no_video | done | error
  room  -> agent: readings {check_no, measured?, supplier_code?, batch_no?} | codes {check_no, codes[]}
                  goto {check_no} | skip | capture | stop
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from sqlalchemy.orm import Session

from app.agent.frames import FrameSampler
from app.checklist import BY_NO, CHECKLIST, Method
from app.core.config import settings
from app.core.database import SessionLocal
from app.models import CheckStatus, Inspection, InspectionStatus
from app.services import imaging
from app.services.video import parse_identity
from app.services.decision import summarize
from app.services.evidence import EvidenceError, record_evidence
from app.services.verification import CheckInputs, required_inputs

log = logging.getLogger("qc.agent")

INPUT_METHODS = {Method.MEASUREMENT, Method.VENDOR_MASTER}
RETRY_REASONS = ("Reshow", "Unable to read")

# Who may send which data-channel message. Call identities are "<role>-<user id>" (see /video-token).
_STAFF = {"qc", "approver", "admin"}
ALLOWED_SENDERS: dict[str, set[str]] = {
    "readings": {"vendor"} | _STAFF,   # vendor types the scale / tape / GSM / supplier value shown on camera
    "goto": {"vendor"} | _STAFF,
    "skip": {"vendor"} | _STAFF,
    "capture": {"vendor"} | _STAFF,
    "stop": {"vendor"} | _STAFF,
    "codes": _STAFF,                   # barcode values decide critical check 6 - never accepted from the vendor
}


def sender_allowed(kind: object, identity: str | None) -> bool:
    """True if a call participant with this identity may send this message type to the agent."""
    if not isinstance(kind, str) or not identity or identity.startswith("qc-agent-"):
        return False
    parsed = parse_identity(identity)   # "<role>-<user id>[-<device>]", issued by /video-token
    return parsed is not None and parsed[0] in ALLOWED_SENDERS.get(kind, set())


class Messenger(Protocol):
    async def send(self, msg: dict) -> None: ...


@dataclass
class AgentTiming:
    settle_s: float = 3.0            # time to bring the item in front of the camera
    window_s: float = 4.0            # frames watched to choose the best one
    no_video_timeout_s: float = 20.0
    input_timeout_s: float = 300.0   # waiting for scale / tape / supplier entry
    remind_s: float = 30.0           # repeat the instruction this often while waiting for a reading / tap
    max_attempts: int = 3
    capture: str = field(default_factory=lambda: settings.agent_capture)   # "tap" | "auto"
    capture_delay_s: float = field(default_factory=lambda: settings.agent_capture_delay_s)   # tap -> photo
    tap_window_s: float = 1.0        # after the countdown: frames watched to choose the sharpest
    idle_after_done_s: float = field(default_factory=lambda: settings.agent_idle_after_done_s)
    status_check_s: float = 15.0     # after "done": how often to look whether the inspection was submitted

    @property
    def tap(self) -> bool:
        return self.capture != "auto"   # anything but "auto" waits for the vendor - never capture unasked


class InspectionController:
    def __init__(self, inspection_id: int, sampler: FrameSampler, messenger: Messenger,
                 timing: AgentTiming | None = None, only: list[int] | None = None,
                 session_factory: Callable[[], Session] = SessionLocal) -> None:
        self.inspection_id = inspection_id
        self.sampler = sampler
        self.messenger = messenger
        self.t = timing or AgentTiming()
        self.only = only
        self.session_factory = session_factory
        self.readings: dict[int, dict] = {}
        self.client_codes: dict[int, list[str]] = {}
        self._wake = asyncio.Event()
        self._goto: int | None = None
        self._skip = False
        self._capture = False
        self._stop = False
        self._current: list[dict] = []   # instruction (+ waiting_for_input) of the running check, for late joiners

    # ---------- incoming messages (call from the transport) ----------
    def handle_message(self, msg: dict) -> None:
        kind = msg.get("type")
        try:
            if kind == "readings":
                self.readings[int(msg["check_no"])] = msg
            elif kind == "codes":
                self.client_codes.setdefault(int(msg["check_no"]), []).extend(str(c) for c in msg.get("codes", []))
            elif kind == "goto":
                self._goto = int(msg["check_no"])
            elif kind == "skip":
                self._skip = True
            elif kind == "capture":
                self._capture = True
            elif kind == "stop":
                self._stop = True
            else:
                return
        except (KeyError, TypeError, ValueError):
            log.warning("bad message %s", msg)
            return
        self._wake.set()

    async def resend_current(self) -> None:
        """Send the running check's instruction again - a vendor who joined or reloaded after it was sent
        would otherwise see nothing until the next check."""
        for msg in list(self._current):
            await self.messenger.send(msg)

    async def _wait_for_reading(self, no: int) -> None:
        """Wait for the typed reading, repeating the instruction every few seconds so it is never missed."""
        deadline = time.monotonic() + self.t.input_timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            await self._sleep(min(self.t.remind_s, remaining), until=lambda: no in self.readings)
            if self._interrupted or self._capture or no in self.readings or time.monotonic() >= deadline:
                return
            await self.resend_current()

    async def _wait_for_capture(self) -> None:
        """Tap mode: wait for "Capture now", repeating the instruction so it is never missed."""
        deadline = time.monotonic() + self.t.input_timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            await self._sleep(min(self.t.remind_s, remaining))
            if self._interrupted or self._capture or time.monotonic() >= deadline:
                return
            await self.resend_current()

    async def _wait_after_done(self) -> bool:
        """After "done": wait for a tap on a check. True = a goto arrived (redo that check), False = leave."""
        deadline = time.monotonic() + self.t.idle_after_done_s
        while not self._stop and (remaining := deadline - time.monotonic()) > 0:
            self._skip = self._capture = False          # stray Skip / Capture taps after "done" mean nothing
            await self._sleep(min(remaining, self.t.status_check_s), until=lambda: self._goto is not None)
            if self._goto is not None:
                return True
            _, _, status = await asyncio.to_thread(self._load)
            if status != InspectionStatus.IN_PROGRESS:   # submitted / decided: nothing left to redo
                return False
        return False

    @property
    def _interrupted(self) -> bool:
        return self._stop or self._skip or self._goto is not None

    async def _sleep(self, seconds: float, until: Callable[[], bool] | None = None) -> None:
        """Sleep, but wake early on goto / skip / stop / capture or when `until()` becomes true."""
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if self._interrupted or self._capture or (until and until()):
                return
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=min(remaining, 0.25))
            except asyncio.TimeoutError:
                pass

    # ---------- DB helpers ----------
    def _load(self) -> tuple[list[int], list[str], str]:
        with self.session_factory() as db:
            insp = db.get(Inspection, self.inspection_id)
            if insp is None:
                raise RuntimeError(f"Inspection {self.inspection_id} not found")
            pending = [c.check_no for c in insp.checks if c.status == CheckStatus.PENDING]
            keys = list((insp.po.size_chart.get(insp.size) or {}).keys())
            return pending, keys, insp.status

    def _fields(self, no: int) -> list[str]:
        with self.session_factory() as db:
            return required_inputs(db.get(Inspection, self.inspection_id), no)

    def _record(self, no: int, jpeg: bytes, inputs: CheckInputs) -> dict:
        with self.session_factory() as db:
            insp = db.get(Inspection, self.inspection_id)
            chk = record_evidence(db, insp, no, jpeg, inputs, source="live_agent")
            newest = chk.evidence[-1] if chk.evidence else None
            suggestion = (((newest.extracted or {}).get("outcome") or {}).get("suggestion")) if newest else None
            return {"status": chk.status, "reason": chk.reason, "observed": chk.observed_value,
                    "expected": chk.expected_value, "confidence": chk.confidence, "suggestion": suggestion,
                    "summary": summarize(insp)}

    # ---------- main loop ----------
    async def run(self) -> None:
        await self.messenger.send({"type": "agent_ready", "inspection_id": self.inspection_id})
        attempted: set[int] = set()
        done_sent = False
        try:
            while not self._stop:
                pending, _, _ = await asyncio.to_thread(self._load)
                if self._goto is not None:
                    no, self._goto = self._goto, None
                    if no not in BY_NO:
                        continue
                else:
                    order = [c.no for c in CHECKLIST if c.no in pending and c.no not in attempted
                             and (self.only is None or c.no in self.only)]
                    if not order:
                        # Before: the agent left here, so a tap on a check after "done" did nothing (#22).
                        pending, _, _ = await asyncio.to_thread(self._load)
                        await self.messenger.send({"type": "done", "pending_checks": pending})
                        done_sent = True
                        if await self._wait_after_done():
                            done_sent = False
                            continue
                        break
                    no = order[0]
                self._skip = False
                done = await self._do_check(no)
                self._current = []
                if done:
                    attempted.add(no)
        except EvidenceError as e:
            await self.messenger.send({"type": "error", "message": str(e)})
            return
        if not done_sent:   # stopped before the end (call ended, stop): still report what is pending
            pending, _, _ = await asyncio.to_thread(self._load)
            await self.messenger.send({"type": "done", "pending_checks": pending})

    async def _do_check(self, no: int) -> bool:
        d = BY_NO[no]
        fields = await asyncio.to_thread(self._fields, no)

        for attempt in range(1, self.t.max_attempts + 1):
            self._capture = False
            text = d.instruction + (" Tap Capture now when it is in view." if self.t.tap else "")
            self._current = [{"type": "instruction", "check_no": no, "title": d.title, "instruction": text,
                              "attempt": attempt, "input_fields": fields, "capture": "tap" if self.t.tap else "auto"}]
            await self.messenger.send(self._current[0])
            if fields and no not in self.readings:
                self._current.append({"type": "waiting_for_input", "check_no": no, "fields": fields})
                await self.messenger.send(self._current[1])
                await self._wait_for_reading(no)
                self._current = self._current[:1]
                if self._interrupted or no not in self.readings:
                    await self.messenger.send({"type": "skipped", "check_no": no,
                                               "reason": "No reading entered" if not self._interrupted else "Interrupted"})
                    return not (self._goto is not None or self._stop)

            self.sampler.decode_barcodes = d.method == Method.BARCODE_MATCH
            started = time.monotonic()
            if self.t.tap and not self._capture:
                self._current.append({"type": "waiting_for_capture", "check_no": no})
                await self.messenger.send(self._current[-1])
                await self._wait_for_capture()
                self._current = self._current[:1]
                if not self._interrupted and not self._capture:
                    self.sampler.decode_barcodes = False
                    await self.messenger.send({"type": "skipped", "check_no": no, "reason": "Capture now not tapped"})
                    return True
            if self.t.tap:
                # Countdown after the tap: the frame at the tap itself shows a hand on the phone, not the item
                # (phone test 2026-12-03). A second tap during the countdown means "now".
                self._capture = False
                if self.t.capture_delay_s > 0:
                    await self.messenger.send({"type": "countdown", "check_no": no,
                                               "seconds": self.t.capture_delay_s})
                    await self._sleep(self.t.capture_delay_s)
                self._capture = False
                window_start = time.monotonic()
                await self._sleep(self.t.tap_window_s)
                self._capture = False
            else:
                await self._sleep(self.t.settle_s)
                window_start = time.monotonic()
                await self._sleep(self.t.window_s)
            if self._interrupted:
                self.sampler.decode_barcodes = False
                await self.messenger.send({"type": "skipped", "check_no": no, "reason": "Interrupted"})
                return not (self._goto is not None or self._stop)

            best = self.sampler.best_since(window_start)
            if best is None:  # camera not sending yet, or a short gap (weak network / quality switch)
                # A tap must not cut this wait short: _sleep stops early while _capture is set, so a tap during a
                # 1 s video gap gave "no video" at once and wasted the check (failover test 2026-12-02).
                self._capture = False
                await self._sleep(self.t.no_video_timeout_s, until=lambda: self.sampler.best_since(window_start) is not None)
                best = self.sampler.best_since(window_start)
            self.sampler.decode_barcodes = False
            if best is None:
                await self.messenger.send({"type": "no_video", "check_no": no,
                                           "message": "No camera video received - check the vendor camera."})
                return True

            reading = self.readings.get(no, {})
            inputs = CheckInputs(
                codes=self.sampler.codes_since(started) + self.client_codes.pop(no, []),
                measured=reading.get("measured") or {},
                supplier_code=reading.get("supplier_code"),
                batch_no=reading.get("batch_no"),
            )
            result = await asyncio.to_thread(self._record, no, imaging.encode_jpeg(best.rgb), inputs)
            log.info("check %s attempt %s -> %s (%s)", no, attempt, result["status"], result["reason"])

            retry = (result["status"] == CheckStatus.MANUAL_REVIEW and result["reason"].startswith(RETRY_REASONS)
                     and attempt < self.t.max_attempts)
            if retry:
                await self.messenger.send({"type": "reshow", "check_no": no, "reason": result["reason"]})
                continue
            await self.messenger.send({"type": "result", "check_no": no, "title": d.title, **{
                k: result[k] for k in ("status", "reason", "observed", "expected", "confidence", "suggestion")},
                "progress": result["summary"]["progress"]})
            return True
        return True
