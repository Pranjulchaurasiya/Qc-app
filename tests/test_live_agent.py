"""Runs the live agent controller against a fake video feed (no LiveKit server needed)."""
import asyncio

import numpy as np
import pytest
from conftest import login, own_vendor_and_po
from PIL import Image

from app.agent.controller import AgentTiming, InspectionController
from app.agent.frames import FrameSampler

FAST = AgentTiming(settle_s=0.05, window_s=0.15, no_video_timeout_s=0.3, input_timeout_s=0.5, max_attempts=3,
                   capture="auto")


class FakeMessenger:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, msg):
        self.sent.append(msg)

    def of(self, kind, no=None):
        return [m for m in self.sent if m["type"] == kind and (no is None or m.get("check_no") == no)]


def fabric(rgb=(30, 40, 90), seed=0):
    rng = np.random.default_rng(seed)
    return np.clip(np.array(rgb) + rng.normal(0, 25, (480, 640, 3)), 0, 255).astype("uint8")


def barcode_frame(text="8901234567890"):
    zxingcpp = pytest.importorskip("zxingcpp")
    code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.EAN13).to_image(scale=3)
    img = Image.new("RGB", (640, 480), "white")
    img.paste(Image.fromarray(np.asarray(code)).convert("RGB"), (60, 120))
    return np.asarray(img)


async def feed(sampler, frame_fn, stop: asyncio.Event, fps=30):
    while not stop.is_set():
        sampler.push(frame_fn())
        await asyncio.sleep(1 / fps)


def new_inspection(client, size):
    vendor, po = own_vendor_and_po(client)
    r = client.post("/api/inspections", headers=vendor, json={"po_id": po["id"], "color_name": "NAVY BLUE", "size": size})
    assert r.status_code == 201, r.text
    return r.json()["id"], vendor


def test_agent_runs_all_checks_from_video(client):
    iid, vendor = new_inspection(client, "L")

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, FAST)
        # the vendor types readings in the UI; they arrive over the data channel
        ctl.handle_message({"type": "readings", "check_no": 8, "measured": {"weight_g": 205}})
        ctl.handle_message({"type": "readings", "check_no": 10, "measured": {"gsm": 200}})
        ctl.handle_message({"type": "readings", "check_no": 15, "measured": {"inner_pack_pcs": 5}})  # pieces counted in the inner pack
        ctl.handle_message({"type": "codes", "check_no": 6, "codes": ["8901234567890", "TF-7788-M"]})
        for no in (17, 18, 19, 20):
            ctl.handle_message({"type": "readings", "check_no": no, "supplier_code": "NOT-NOMINATED"})
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, lambda: fabric(seed=np.random.randint(1e6)), stop))
        await ctl.run()
        stop.set()
        await feeder
        return msgr

    msgr = asyncio.run(scenario())
    results = {m["check_no"]: m["status"] for m in msgr.of("result")}

    assert msgr.sent[0]["type"] == "agent_ready" and msgr.sent[-1]["type"] == "done"
    assert len(msgr.of("instruction")) >= 20 - 1            # every check was announced (9 skipped -> still announced)
    assert results[6] == "pass"                              # codes match PO
    assert results[8] == "pass"                              # 205 g within 210 +/- 10
    assert results[10] == "fail"                             # 200 gsm vs 180 +/- 8
    assert all(results[n] == "fail" for n in (17, 18, 19, 20))  # supplier not nominated
    assert results[16] == "manual_review"                    # mock AI never passes visual checks
    # size L has no size chart on the demo PO -> reading fields empty -> check 9 goes to QC
    assert results[9] == "manual_review"

    qc = login(client, "qc", "qc123")
    detail = client.get(f"/api/inspections/{iid}", headers=qc).json()
    assert detail["progress"] == "20 of 20 checks completed"


def test_agent_asks_to_reshow_blurry_frames_and_reads_barcode_from_video(client):
    iid, _ = new_inspection(client, "S")

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, FAST, only=[16, 6])
        # checks run in checklist order: 6 (barcode) first, then 16 (ironing)
        state = {"frame": barcode_frame()}                   # vendor shows the barcode label

        async def vendor_reacts():
            while not msgr.of("instruction", 16):
                await asyncio.sleep(0.01)
            state["frame"] = np.full((480, 640, 3), 120, dtype="uint8")  # garment out of focus
            while not msgr.of("reshow", 16):
                await asyncio.sleep(0.01)
            state["frame"] = fabric()                        # vendor refocuses

        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, lambda: state["frame"], stop))
        reactor = asyncio.create_task(vendor_reacts())
        await ctl.run()
        stop.set()
        await feeder
        reactor.cancel()
        return msgr

    msgr = asyncio.run(scenario())
    assert msgr.of("reshow", 16), "agent should ask to reshow the blurry item"
    r16 = msgr.of("result", 16)[0]
    assert "Reshow" not in r16["reason"]                     # final verdict came from a sharp frame
    # barcode decoded from the video itself; taffeta not shown -> QC confirms
    r6 = msgr.of("result", 6)[0]
    assert "8901234567890" in r6["observed"]
    assert r6["status"] == "manual_review" and "taffeta" in r6["reason"]


def test_agent_reports_missing_video(client):
    iid, _ = new_inspection(client, "S")   # its own inspection (before: the previous test's - order mattered)

    async def scenario():
        msgr = FakeMessenger()
        await InspectionController(iid, FrameSampler(), msgr, FAST, only=[12]).run()
        return msgr

    msgr = asyncio.run(scenario())
    assert msgr.of("no_video", 12)


def test_vendor_who_joins_late_still_gets_the_instruction(client):
    """Seen on 2026-11-30: the vendor page reloaded after the instruction was sent and showed nothing for minutes.
    The agent now repeats the instruction while it waits for a reading and re-sends it when a vendor joins."""
    import uuid
    admin = login(client, "admin", "admin123")
    code = f"V-{uuid.uuid4().hex[:6]}"
    po = client.post("/api/pos", headers=admin, json={
        "po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": code, "article_number": "A", "style_number": "S",
        "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["M"],
        "weight_target_g": 200, "weight_tolerance_g": 10}).json()
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    iid = client.post("/api/inspections", headers=login(client, name, "secret-pass-1"),
                      json={"po_id": po["id"], "color_name": "NAVY", "size": "M"}).json()["id"]
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.1, input_timeout_s=0.5, remind_s=0.1,
                         capture="auto")

    async def scenario():
        msgr = FakeMessenger()
        ctl = InspectionController(iid, FrameSampler(), msgr, timing, only=[8])   # weight: needs a typed reading
        task = asyncio.create_task(ctl.run())
        await asyncio.sleep(0.05)
        before = len(msgr.of("instruction", 8))
        await ctl.resend_current()                     # what the worker does when a vendor joins
        after_join = len(msgr.of("instruction", 8))
        await task
        return msgr, before, after_join, ctl

    msgr, before, after_join, ctl = asyncio.run(scenario())
    assert before == 1 and after_join == 2
    assert len(msgr.of("instruction", 8)) >= 4         # repeated every remind_s while waiting (0.5 s / 0.1 s)
    assert len(msgr.of("waiting_for_input", 8)) == len(msgr.of("instruction", 8))
    assert msgr.of("skipped", 8)[0]["reason"] == "No reading entered"
    assert ctl._current == []                          # nothing stale is re-sent after the check ended


def _own_inspection(client):
    """Fresh PO + vendor, so no other test's open inspection gets in the way."""
    import uuid
    admin = login(client, "admin", "admin123")
    code = f"V-{uuid.uuid4().hex[:6]}"
    po = client.post("/api/pos", headers=admin, json={
        "po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": code, "article_number": "A", "style_number": "S",
        "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["M"]}).json()
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    return client.post("/api/inspections", headers=login(client, name, "secret-pass-1"),
                       json={"po_id": po["id"], "color_name": "NAVY", "size": "M"}).json()["id"]


TAP = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.3, input_timeout_s=0.6, remind_s=0.1, capture="tap")


def test_tap_mode_captures_only_after_capture_now(client):
    """Seen on 2026-12-01: auto mode captured the vendor's face while they were getting the item ready.
    In tap mode nothing is captured until the vendor taps Capture now."""
    iid = _own_inspection(client)

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, TAP, only=[16])
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        task = asyncio.create_task(ctl.run())
        await asyncio.sleep(0.3)                       # longer than settle + window: auto mode would have captured
        waited = (list(msgr.of("result", 16)), list(msgr.of("waiting_for_capture", 16)))
        ctl.handle_message({"type": "capture"})        # vendor taps Capture now
        await task
        stop.set()
        await feeder
        return msgr, waited

    msgr, (early_results, waiting) = asyncio.run(scenario())
    assert early_results == [] and waiting                  # nothing captured before the tap
    assert "Tap Capture now" in msgr.of("instruction", 16)[0]["instruction"]
    assert msgr.of("instruction", 16)[0]["capture"] == "tap"
    assert len(msgr.of("instruction", 16)) >= 2             # repeated while waiting for the tap
    assert msgr.of("result", 16)                            # captured after the tap


def test_tap_mode_never_tapped_leaves_check_pending(client):
    iid = _own_inspection(client)

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        await InspectionController(iid, sampler, msgr, TAP, only=[16]).run()
        stop.set()
        await feeder
        return msgr

    msgr = asyncio.run(scenario())
    assert msgr.of("skipped", 16)[0]["reason"] == "Capture now not tapped" and not msgr.of("result", 16)
    assert 16 in msgr.sent[-1]["pending_checks"]            # no evidence saved, QC sees it still pending


def test_tap_is_the_default_and_unknown_values_wait_for_the_vendor(monkeypatch):
    from app.core.config import Settings, settings
    assert Settings.model_fields["agent_capture"].default == "tap"
    monkeypatch.setattr(settings, "agent_capture", "something-else")
    assert AgentTiming().tap is True and AgentTiming(capture="auto").tap is False


def test_tap_during_a_short_video_gap_waits_for_video(client):
    """Failover test 2026-12-02: video paused ~1-2 s on quality switches; a tap in that gap got "no video" at once
    (the tap cut the 20 s wait short) and the check was skipped. The agent must wait for the next frames."""
    iid = _own_inspection(client)
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=3, input_timeout_s=2, remind_s=1, capture="tap")

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, timing, only=[16])
        task = asyncio.create_task(ctl.run())
        while not msgr.of("waiting_for_capture", 16):
            await asyncio.sleep(0.01)
        ctl.handle_message({"type": "capture"})        # tap while no frame has arrived for a while
        await asyncio.sleep(0.5)                       # video comes back half a second later
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        await task
        stop.set()
        await feeder
        return msgr

    msgr = asyncio.run(scenario())
    assert not msgr.of("no_video", 16) and msgr.of("result", 16)


def test_after_done_a_tap_on_a_check_redoes_it_and_submit_ends_the_agent(client):
    """#22: the page says "tap a check to redo it" after "done", but the agent had already left the call."""
    from app.core.database import SessionLocal
    from app.models import Inspection, InspectionStatus
    iid = _own_inspection(client)
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.5, input_timeout_s=0.5, capture="auto",
                         idle_after_done_s=30, status_check_s=0.1)

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, timing, only=[16])
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        task = asyncio.create_task(ctl.run())
        while not msgr.of("done"):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert not task.done()                                   # still in the call after "done"
        ctl.handle_message({"type": "goto", "check_no": 16})     # QC / vendor taps check 16
        while len(msgr.of("done")) < 2:
            await asyncio.sleep(0.01)
        with SessionLocal() as db:                                # vendor submits the inspection
            db.get(Inspection, iid).status = InspectionStatus.SUBMITTED
            db.commit()
        await asyncio.wait_for(task, timeout=5)                   # agent leaves by itself
        stop.set()
        await feeder
        return msgr

    msgr = asyncio.run(scenario())
    assert len(msgr.of("result", 16)) == 2 and len(msgr.of("done")) == 2


def test_after_done_the_agent_leaves_when_idle_and_ignores_stray_taps(client):
    iid = _own_inspection(client)
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.5, input_timeout_s=0.5, capture="auto",
                         idle_after_done_s=0.6, status_check_s=0.1)

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, timing, only=[16])
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        task = asyncio.create_task(ctl.run())
        while not msgr.of("done"):
            await asyncio.sleep(0.01)
        ctl.handle_message({"type": "capture"})                  # stray taps after "done"
        ctl.handle_message({"type": "skip"})
        started = asyncio.get_event_loop().time()
        await asyncio.wait_for(task, timeout=5)
        waited = asyncio.get_event_loop().time() - started
        stop.set()
        await feeder
        return msgr, waited

    msgr, waited = asyncio.run(scenario())
    assert 0.4 < waited < 3                                       # stayed for the idle time, then left
    assert len(msgr.of("result", 16)) == 1 and len(msgr.of("done")) == 1   # stray taps did nothing


def test_tap_counts_down_and_takes_the_photo_after_it(client):
    """Phone test 2026-12-03: "how can I show the item and tap at the same time?" - the photo was the frame at the
    tap (a hand on the phone). Now the agent counts down AGENT_CAPTURE_DELAY_S and takes the photo after it."""
    from app.core.config import Settings
    assert Settings.model_fields["agent_capture_delay_s"].default == 3
    iid = _own_inspection(client)
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.3, input_timeout_s=2, remind_s=1,
                         capture="tap", capture_delay_s=0.4, tap_window_s=0.15)
    hand = lambda: np.full((480, 640, 3), 120, "uint8")     # flat, blurry: would come back "Reshow item"
    showing = {"frame": hand}

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, timing, only=[16])
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, lambda: showing["frame"](), stop))
        task = asyncio.create_task(ctl.run())
        while not msgr.of("waiting_for_capture", 16):
            await asyncio.sleep(0.01)
        ctl.handle_message({"type": "capture"})        # tap while the hand is still on the phone
        await asyncio.sleep(0.2)
        early = list(msgr.of("result", 16)) + list(msgr.of("reshow", 16))
        showing["frame"] = fabric                      # item held up during the countdown
        await task
        stop.set()
        await feeder
        return msgr, early

    msgr, early = asyncio.run(scenario())
    assert msgr.of("countdown", 16)[0]["seconds"] == 0.4
    assert early == []                                     # nothing taken during the countdown
    assert not msgr.of("reshow", 16) and msgr.of("result", 16)   # photo of the item, not the hand


def test_second_tap_during_countdown_takes_the_photo_now(client):
    iid = _own_inspection(client)
    timing = AgentTiming(settle_s=0.05, window_s=0.1, no_video_timeout_s=0.3, input_timeout_s=2, remind_s=1,
                         capture="tap", capture_delay_s=5, tap_window_s=0.1)

    async def scenario():
        sampler, msgr = FrameSampler(), FakeMessenger()
        ctl = InspectionController(iid, sampler, msgr, timing, only=[16])
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(sampler, fabric, stop))
        task = asyncio.create_task(ctl.run())
        while not msgr.of("waiting_for_capture", 16):
            await asyncio.sleep(0.01)
        ctl.handle_message({"type": "capture"})
        while not msgr.of("countdown", 16):
            await asyncio.sleep(0.01)
        started = asyncio.get_running_loop().time()
        ctl.handle_message({"type": "capture"})        # "now"
        await task
        stop.set()
        await feeder
        return msgr, asyncio.get_running_loop().time() - started

    msgr, took = asyncio.run(scenario())
    assert msgr.of("result", 16) and took < 3              # did not wait the 5 s countdown
