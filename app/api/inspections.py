"""Video inspection flow - BRD steps 2 to 5."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.agent.runner import latest_job, request_agent
from app.api.deps import current_user, get_inspection_for, get_po_for, inspection_load, require
from app.checklist import BY_NO, CHECKLIST, SHOWN_REFERENCES, TAG_CHECKS
from app.core.config import settings
from app.core.database import get_db
from app.models import CheckDocument, CheckResult, CheckStatus, Evidence, Inspection, InspectionStatus, PurchaseOrder, Role, User
from app.schemas import (CheckOut, DecisionIn, FactoryLocationIn, InspectionCreate, InspectionOut, LocationIn, ResetIn,
                         ReviewIn, VideoTokenOut)
from app.services import alerts, autopilot, geofence, history, integrity, jobs, po_data, rca, report, sample_features, storage, uploads, video
from app.services.decision import summarize
from app.services.evidence import EvidenceError, record_evidence, reset_check
from app.services.verification import CheckInputs, applicable_references, required_inputs

router = APIRouter(prefix="/api/inspections", tags=["inspections"])


def _check_out(c: CheckResult, insp: Inspection, with_rca: bool = True) -> CheckOut:
    d = BY_NO[c.check_no]
    return CheckOut.model_validate(c).model_copy(update={
        "title": d.title, "instruction": d.instruction, "critical": d.critical, "method": d.method,
        "input_fields": required_inputs(insp, c.check_no), "evidence_count": len(c.evidence),
        "evidence_ids": [e.id for e in c.evidence],
        "ai_rca": rca.latest(c) if with_rca else None,
        "integrity": integrity.latest(c) if with_rca else None,
        "ai_suggestion": _suggestion(c) if with_rca else None})


def _suggestion(c: CheckResult) -> str | None:
    newest = c.evidence[-1] if c.evidence else None
    return ((newest.extracted or {}).get("outcome") or {}).get("suggestion") if newest is not None else None


def _out(insp: Inspection, with_rca: bool = True) -> InspectionOut:
    s = summarize(insp)
    po = insp.po
    return InspectionOut.model_validate(insp).model_copy(update={
        "po_number": po.po_number, "asn_number": po.asn_number, "article_number": po_data.codes_for(po, insp.size).article_number,
        "vendor_code": po.vendor_code, "session_code": integrity.code_for(insp),
        "location": geofence.for_inspection(object_session(insp), insp) if object_session(insp) else None,
        "progress": s["progress"], "summary": s["state"],
        "checks": [_check_out(c, insp, with_rca) for c in insp.checks]})


def _check(insp: Inspection, no: int) -> CheckResult:
    chk = next((c for c in insp.checks if c.check_no == no), None)
    if not chk:
        raise HTTPException(404, "Checklist point not found")
    return chk


@router.post("", response_model=InspectionOut, status_code=201)
def start_inspection(body: InspectionCreate, db: Session = Depends(get_db), user: User = Depends(require(Role.VENDOR))):
    po = get_po_for(db, body.po_id, user)
    if body.size not in po.sizes:
        raise HTTPException(422, f"Size must be one of {po.sizes}")
    # The PO has one color: a typo here would make the color check, references and history use the wrong color.
    if " ".join(body.color_name.split()).casefold() != " ".join(po.color_name.split()).casefold():
        raise HTTPException(422, f"Color must be the PO color '{po.color_name}'")
    color = po.color_name
    previous = db.scalar(select(Inspection).where(Inspection.po_id == po.id, Inspection.color_name == color,
                                                  Inspection.size == body.size).order_by(Inspection.id.desc()))
    if previous and previous.status in (InspectionStatus.IN_PROGRESS, InspectionStatus.SUBMITTED):
        raise HTTPException(409, f"Inspection {previous.id} is still open for this PO/color/size")
    insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name=color, size=body.size,
                      inspection_type=body.inspection_type, session_code=integrity.new_code(),
                      parent_inspection_id=previous.id if previous and previous.status == InspectionStatus.REINSPECTION else None,
                      checks=[CheckResult(check_no=c.no) for c in CHECKLIST])
    db.add(insp)
    db.commit()
    insp.video_room = f"qc-{insp.id}"
    db.commit()
    return _out(insp)


@router.get("", response_model=list[InspectionOut])
def list_inspections(status: str | None = None,
                     limit: int | None = Query(None, ge=1, le=1000, description="Page size (newest first); all if empty"),
                     offset: int = Query(0, ge=0),
                     db: Session = Depends(get_db), user: User = Depends(current_user)):
    q = select(Inspection).options(*inspection_load(light_evidence=True)).order_by(Inspection.id.desc())
    if user.role == Role.VENDOR:  # same rule as opening one (get_inspection_for): all inspections of the vendor's POs
        q = q.join(PurchaseOrder).where(PurchaseOrder.vendor_code == user.vendor_code)
    if status:
        q = q.where(Inspection.status == status)
    if limit is not None:
        q = q.limit(limit).offset(offset)
    return [_out(i, with_rca=False) for i in db.scalars(q).all()]   # RCA on the detail view only


@router.get("/{insp_id}", response_model=InspectionOut)
def get_inspection(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return _out(get_inspection_for(db, insp_id, user))


@router.post("/{insp_id}/video-token", response_model=VideoTokenOut)
def video_token(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Vendor publishes camera; QC / approver join to watch and guide."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status != InspectionStatus.IN_PROGRESS:  # no call once submitted or decided
        raise HTTPException(409, "Inspection is not in progress")
    if not video.livekit_enabled():
        raise HTTPException(503, "Video not configured - set LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET")
    # everyone may publish (QC talks to the vendor); the agent only watches identities starting with "vendor-".
    # One identity per device, so a second device of the same user does not kick the first out of the call.
    token = video.room_token(insp.video_room, video.device_identity(user.role, user.id),
                             user.full_name or user.username, can_publish=True)
    return VideoTokenOut(url=settings.livekit_url, room=insp.video_room, token=token)


def _job_out(job) -> dict:
    return {"job_id": job.id, "job_status": job.status, "attempts": job.attempts, "worker": job.worker,
            "started_at": job.started_at, "heartbeat_at": job.heartbeat_at, "finished_at": job.finished_at,
            "exit_code": job.exit_code, "error": job.error}


@router.post("/{insp_id}/agent", status_code=202)
def start_agent(insp_id: int, db: Session = Depends(get_db), user: User = Depends(require(Role.VENDOR, Role.QC))):
    """Start the live QC agent: it joins the video call, guides the vendor and verifies frames itself.
    The request is queued in the database; an agent runner (inside the API or a separate service, see
    AGENT_RUNNER) starts it. Only one agent per inspection, even if vendor and QC press start together."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise HTTPException(409, "Inspection is not in progress")
    if not video.livekit_enabled():
        raise HTTPException(503, "Video not configured - set LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET")
    job, created = request_agent(db, insp.id, user.id)
    return {"status": "started" if created else "already_running", "room": insp.video_room, **_job_out(job)}


@router.get("/{insp_id}/agent")
def agent_status(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    get_inspection_for(db, insp_id, user)
    job = latest_job(db, insp_id)
    if job is None:
        return {"status": "not_started"}
    simple = {"requested": "starting", "running": "running"}.get(job.status, "finished")
    return {"status": simple, **_job_out(job)}


@router.post("/{insp_id}/checks/{check_no}/evidence", response_model=CheckOut)
def submit_evidence(
    insp_id: int,
    check_no: int,
    frame: UploadFile = File(..., description="JPEG/PNG frame captured from the live video"),
    codes: str = Form("", description="Comma-separated barcode values read by QC. Ignored for vendors: "
                                      "the server decodes barcodes from the frame itself"),
    measured: str = Form("", description='JSON readings, e.g. {"weight_g": 212}'),
    supplier_code: str = Form(""),
    batch_no: str = Form("", description="Supplier batch number (checks 18-20 pocketing / zip / poly bag)"),
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.VENDOR, Role.QC)),
):
    """Capture evidence for one checklist point and run AI / rule verification on it (BRD step 3-4)."""
    # Plain `def` on purpose: image processing and the AI call are blocking, so FastAPI runs this in its
    # thread pool. As `async def` it would freeze the event loop (every other request) during each check.
    insp = get_inspection_for(db, insp_id, user)
    try:
        readings = json.loads(measured) if measured else {}
        if not isinstance(readings, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "measured must be a JSON object")
    # Barcode values decide critical check 6, so a vendor must not be able to type them in: for vendors only
    # codes the server decodes from the uploaded frame count. Same rule as the live call (controller.ALLOWED_SENDERS).
    client_codes = [] if user.role == Role.VENDOR else [c.strip() for c in codes.split(",") if c.strip()]
    inputs = CheckInputs(codes=client_codes, measured=readings,
                         supplier_code=supplier_code.strip() or None, batch_no=batch_no.strip() or None)
    try:
        chk = record_evidence(db, insp, check_no, uploads.read_image(frame)[0], inputs, source="upload")
    except EvidenceError as e:
        raise HTTPException(409 if "progress" in str(e) else 422, str(e))
    return _check_out(chk, insp)


@router.get("/{insp_id}/history")
def inspection_history(insp_id: int, db: Session = Depends(get_db),
                       user: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """QC's saved history of the inspection, newest first (services/history.py). Not for vendors: it carries the
    AI's reasons and the anti-fraud flags."""
    return history.build(db, get_inspection_for(db, insp_id, user))


@router.post("/{insp_id}/location", status_code=204)
def share_location(insp_id: int, body: LocationIn, db: Session = Depends(get_db), user: User = Depends(require(Role.VENDOR))):
    """The vendor's phone sends its location while the inspection is open (geofence). Kept as the latest fix;
    every capture stores the fix it was taken with."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise HTTPException(409, "Inspection is not in progress")
    now = datetime.now(timezone.utc).isoformat()
    insp.vendor_geo = ({"lat": body.lat, "lng": body.lng, "accuracy": body.accuracy, "at": now} if body.lat is not None
                       else {"reason": body.reason.strip() or "location not shared", "at": now})
    db.commit()


@router.post("/{insp_id}/factory-location", response_model=InspectionOut)
def confirm_factory_location(insp_id: int, body: FactoryLocationIn | None = None, db: Session = Depends(get_db),
                             user: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """Save the vendor's factory point: QC confirms the location this inspection was taken at, or an admin
    gives the coordinates. Later inspections of the vendor are checked against it."""
    insp = get_inspection_for(db, insp_id, user)
    body = body or FactoryLocationIn()
    if body.lat is not None and body.lng is not None:
        if user.role != Role.ADMIN:
            raise HTTPException(403, "Only an admin can type a factory location; QC confirms the vendor's location")
        lat, lng, source = body.lat, body.lng, "admin"
    else:
        fix = insp.vendor_geo or {}
        if fix.get("lat") is None:
            raise HTTPException(409, "The vendor's phone has not shared a location for this inspection")
        lat, lng, source = fix["lat"], fix["lng"], "qc_confirmed"
    geofence.set_site(db, insp.po.vendor_code, lat, lng, body.radius_m, user.id, source, insp.id)
    db.commit()
    return _out(insp)


@router.post("/{insp_id}/submit", response_model=InspectionOut)
def submit(insp_id: int, db: Session = Depends(get_db), user: User = Depends(require(Role.VENDOR))):
    insp = get_inspection_for(db, insp_id, user)
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise HTTPException(409, "Already submitted")
    pending = [c.check_no for c in insp.checks if c.status == CheckStatus.PENDING]
    if pending:
        raise HTTPException(422, f"Checks not done yet: {pending}")
    insp.status = InspectionStatus.SUBMITTED
    insp.submitted_at = datetime.now(timezone.utc)
    db.commit()
    return _out(insp)


@router.post("/{insp_id}/checks/{check_no}/review", response_model=InspectionOut)
def review_check(insp_id: int, check_no: int, body: ReviewIn, db: Session = Depends(get_db),
                 user: User = Depends(require(Role.QC, Role.APPROVER))):
    """QC team resolves Manual Review / overrides an AI result. AI result is kept in ai_status for audit."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status not in (InspectionStatus.IN_PROGRESS, InspectionStatus.SUBMITTED):
        raise HTTPException(409, "Inspection already decided")
    chk = _check(insp, check_no)
    if body.status == "pass" and not chk.evidence:
        raise HTTPException(422, "Cannot pass a check without evidence")
    previous_status = chk.status
    chk.status = body.status
    chk.reviewer_id = user.id
    chk.reviewer_comment = body.comment
    chk.corrective_action = body.corrective_action
    alert_job = None
    if BY_NO[check_no].critical and body.status == CheckStatus.FAIL and previous_status != CheckStatus.FAIL:
        alert_job = alerts.notify_critical(db, insp, check_no, body.comment or chk.reason,
                                           by=user.full_name or user.username)
    db.commit()
    jobs.kick(db, alert_job)
    return _out(insp)


@router.post("/{insp_id}/checks/{check_no}/reset", response_model=InspectionOut)
def reset_check_captures(insp_id: int, check_no: int, body: ResetIn | None = None, db: Session = Depends(get_db),
                         user: User = Depends(require(Role.QC, Role.APPROVER))):
    """QC resets a check (wrong / unclear photo): it goes back to Pending and the vendor captures it again.
    The earlier photos are kept in the audit trail, not deleted."""
    insp = get_inspection_for(db, insp_id, user)
    try:
        reset_check(db, insp, check_no, user, (body.reason if body else "").strip())
    except EvidenceError as e:
        raise HTTPException(409 if "progress" in str(e) or "Nothing" in str(e) else 404, str(e))
    return _out(insp)


@router.post("/{insp_id}/decision", response_model=InspectionOut)
def final_decision(insp_id: int, body: DecisionIn, db: Session = Depends(get_db),
                   user: User = Depends(require(Role.APPROVER))):
    """BRD step 5 / section 7: final Pass / Fail / Reinspection by QC authority."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status != InspectionStatus.SUBMITTED:
        raise HTTPException(409, "Inspection must be submitted first")
    s = summarize(insp)
    if body.decision == "passed":
        if s["open_reviews"]:
            raise HTTPException(422, f"Resolve manual reviews first: {s['open_reviews']}")
        if s["critical_failures"] and not body.record_exception:
            raise HTTPException(422, f"Critical failures {s['critical_failures']} block approval "
                                     "unless an authorized exception is recorded")
        if s["critical_failures"] and not body.note.strip():
            raise HTTPException(422, "Exception requires a note")
        insp.exception_recorded = bool(s["critical_failures"])
    insp.status = body.decision
    insp.decision_note = body.note
    insp.decided_by_id = user.id
    insp.decided_at = datetime.now(timezone.utc)
    db.commit()
    return _out(insp)


@router.post("/{insp_id}/checks/{check_no}/documents", response_model=CheckOut, status_code=201)
def upload_document(insp_id: int, check_no: int, file: UploadFile = File(..., description="PDF, JPEG or PNG"),
                    note: str = Form("", max_length=500), db: Session = Depends(get_db),
                    user: User = Depends(require(Role.VENDOR, Role.QC, Role.APPROVER))):
    """Attach a supporting document to a check (BRD 4D: carton grade / dimensions / board strength test report,
    or any certificate). QC reads it when deciding; the system never judges it."""
    insp = get_inspection_for(db, insp_id, user)
    if insp.status not in (InspectionStatus.IN_PROGRESS, InspectionStatus.SUBMITTED):
        raise HTTPException(409, "Inspection already decided")
    chk = _check(insp, check_no)
    data, ext, content_type = uploads.read_document(file)
    path = storage.save_file(data, f"documents/{insp.id}/{check_no}", ext)
    name = _safe_name(Path(file.filename or f"document{ext}").stem)[:100] + ext
    chk.documents.append(CheckDocument(file_path=path, filename=name, content_type=content_type,
                                       note=note.strip(), uploaded_by_id=user.id))
    db.commit()
    return _check_out(chk, insp)


@router.get("/{insp_id}/documents/{doc_id}")
def get_document(insp_id: int, doc_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    insp = get_inspection_for(db, insp_id, user)
    doc = db.get(CheckDocument, doc_id)
    if not doc or doc.check_result_id not in {c.id for c in insp.checks}:
        raise HTTPException(404, "Document not found")
    try:
        data = storage.read_file(doc.file_path)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Document file missing from storage")
    return Response(data, media_type=doc.content_type,
                    headers={"Content-Disposition": f'attachment; filename="{doc.filename}"'})


@router.post("/autopilot/run")
def run_autopilot(db: Session = Depends(get_db), _: User = Depends(require(Role.ADMIN))):
    """Run one autopilot pass now (it also runs on its own every AUTOPILOT_CHECK_MINUTES when enabled)."""
    if not settings.autopilot_enabled:
        raise HTTPException(409, "Autopilot is off (AUTOPILOT_ENABLED=false)")
    return {"approved": autopilot.run_once(db)}


@router.post("/{insp_id}/reopen", response_model=InspectionOut)
def reopen(insp_id: int, db: Session = Depends(get_db), user: User = Depends(require(Role.QC, Role.APPROVER))):
    """QC takes back an auto-approved inspection: it returns to 'submitted' for a human decision."""
    insp = get_inspection_for(db, insp_id, user)
    if not autopilot.is_auto_approved(insp):
        raise HTTPException(409, "Only an auto-approved inspection can be reopened")
    insp.decision_note = f"Reopened by {user.full_name or user.username} (was: {insp.decision_note})"
    insp.status = InspectionStatus.SUBMITTED
    insp.decided_at = None
    db.commit()
    return _out(insp)


@router.get("/{insp_id}/references")
def inspection_references(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """What QC matches each check against: the approved reference images that apply to this inspection's color and
    size (PP sample, SRM tag / TF artwork, sealer ...) and the expected tag values of this size from the PO."""
    insp = get_inspection_for(db, insp_id, user)
    refs = applicable_references(db, insp)
    # this size's own artwork first, then ones for all sizes
    refs.sort(key=lambda r: (r.size is None, r.color_name is None))
    by_kind: dict[str, list[dict]] = {}
    for r in refs:
        by_kind.setdefault(r.kind, []).append(
            {"id": r.id, "kind": r.kind, "size": r.size, "note": r.note,
             "url": f"/api/pos/{insp.po_id}/references/{r.id}/file", "_ref": r})
    checks = {}
    for no, kinds in SHOWN_REFERENCES.items():
        shown = [x for k in kinds for x in by_kind.get(k, [])]
        if no in (7, 11, 12, 13) and by_kind.get("sealer"):
            shown = [x for x in shown if x["kind"] == "sealer"]   # the sealer, when there is one, is what counts
        if shown:
            # each sample photo with the features this check compares ("status" pending -> AI still reading it)
            checks[str(no)] = [{**{k: v for k, v in x.items() if k != "_ref"},
                                "features": sample_features.for_check(x["_ref"], no),
                                "features_status": (x["_ref"].features or {}).get("status", "")
                                if x["kind"] in sample_features.KINDS else ""} for x in shown]
    return {"tag": po_data.tag_spec(insp.po, insp.size), "tag_checks": list(TAG_CHECKS), "checks": checks}


@router.get("/{insp_id}/evidence/{evidence_id}")
def get_evidence_image(insp_id: int, evidence_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """The captured frame, so QC / approver can see what the vendor showed."""
    insp = get_inspection_for(db, insp_id, user)
    ev = db.get(Evidence, evidence_id)
    if not ev or ev.check.inspection_id != insp.id:
        raise HTTPException(404, "Evidence not found")
    try:
        data = storage.read_file(ev.file_path)
    except FileNotFoundError:
        raise HTTPException(404, "Evidence file missing from storage")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def _safe_name(text: str) -> str:
    """PO number made safe for a download file name / HTTP header (no quotes, slashes or line breaks)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)[:64]


def _report_data(db: Session, insp: Inspection) -> tuple[list[Inspection], report.ReportExtras]:
    """Reinspection history, reviewer / approver names and approved references for the report (BRD section 8)."""
    history = db.scalars(select(Inspection).where(Inspection.po_id == insp.po_id, Inspection.color_name == insp.color_name,
                                                  Inspection.size == insp.size).order_by(Inspection.id)).all()
    user_ids = {c.reviewer_id for c in insp.checks if c.reviewer_id} | {insp.decided_by_id} - {None}
    names = {u.id: u.full_name or u.username for u in db.scalars(select(User).where(User.id.in_(user_ids)))} if user_ids else {}
    refs = [report.Reference(r.kind, r.color_name, r.size, r.note, r.file_path) for r in applicable_references(db, insp)]
    return list(history), report.ReportExtras(names=names, references=refs)


@router.get("/{insp_id}/report.xlsx")
def download_report(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    insp = get_inspection_for(db, insp_id, user)
    content = report.build_excel(insp, *_report_data(db, insp))
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="QC_{_safe_name(insp.po.po_number)}_{insp.id}.xlsx"'})


@router.get("/{insp_id}/report.pdf")
def download_report_pdf(insp_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    insp = get_inspection_for(db, insp_id, user)
    content = report.build_pdf(insp, *_report_data(db, insp))
    return Response(content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="QC_{_safe_name(insp.po.po_number)}_{insp.id}.pdf"'})
