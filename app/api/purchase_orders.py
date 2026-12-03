"""Reference master: PO data and approved PPS / sealer images (BRD step 1)."""
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import current_user, get_po_for, require
from app.core.database import get_db
from app.models import AsnShipment, Inspection, PoSupplier, PurchaseOrder, ReferenceAsset, Role, User
from app.schemas import AsnIn, POCreate, POOut, POUpdate, PoSupplierIn, PoSupplierOut, ReferenceOut, SrmFetchIn, SrmImportOut
from app.services import jobs, sample_features, srm_api, srm_files, storage, uploads
from app.services.verification import release_connection

router = APIRouter(prefix="/api/pos", tags=["purchase orders"])

# Reference kinds the checks look for (checklist.reference_kind). Anything else would be stored but never used.
# barcode_tag / taffeta: the SRM tag artwork, shown to QC next to checks 2, 5 and 6.
REFERENCE_KINDS = ("pps", "sealer", "main_label", "size_label", "packing", "barcode_tag", "taffeta")


@router.get("", response_model=list[POOut])
def list_pos(db: Session = Depends(get_db), user: User = Depends(current_user)):
    q = select(PurchaseOrder).order_by(PurchaseOrder.id.desc())
    if user.role == Role.VENDOR:
        q = q.where(PurchaseOrder.vendor_code == user.vendor_code)
    return db.scalars(q).all()


@router.post("", response_model=POOut, status_code=201)
def create_po(body: POCreate, db: Session = Depends(get_db), _: User = Depends(require(Role.ADMIN))):
    """In production this is replaced by a sync job from the SRM/ERP PO tables."""
    if db.scalar(select(PurchaseOrder).where(PurchaseOrder.po_number == body.po_number)):
        raise HTTPException(409, "PO already exists")
    po = PurchaseOrder(**body.model_dump())
    db.add(po)
    db.commit()
    return po


@router.post("/srm-files", response_model=SrmImportOut)
def import_srm_files(
    po_txt: UploadFile | None = File(None, description="SRM 'Download PO' TXT: one line per size"),
    barcode_pdf: UploadFile | None = File(None, description="SRM barcode / price tag PDF, one page per size"),
    tf_pdf: UploadFile | None = File(None, description="SRM taffeta (TF) PDF, one page per size"),
    pp_photo: UploadFile | None = File(None, description="Approved PP sample photo (JPEG / PNG)"),
    po_number: str = Form("", description="Needed only when no PO TXT is sent"),
    vendor_code: str = Form("", description="Needed only when the PO is new"),
    mc: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.QC, Role.ADMIN)),
):
    """Option A of 'prepare the PO from SRM' (2026-12-03): the files the SRM portal gives for a PO.
    The PO TXT creates / updates the PO with every size's expected tag values (EAN, inch size, MRP, season,
    design, style); the tag and TF PDFs become per-size reference images and the PP photo the PPS reference,
    so QC sees what each check is matched against. PO data from the TXT: admin only; QC may add the files."""
    created, has_txt = False, po_txt is not None and bool(po_txt.filename)
    if has_txt:
        if user.role != Role.ADMIN:
            raise HTTPException(403, "Only admin loads PO data - QC can add the tag / TF PDFs and PP photo")
        raw = po_txt.file.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise HTTPException(413, "PO file is larger than 1 MB")
        po, created = _load_po_txt(db, raw.decode("utf-8", errors="replace"), vendor_code, mc)
    else:
        po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.po_number == po_number.strip()))
        if po is None:
            raise HTTPException(404, "PO not found - send the PO TXT first")
        get_po_for(db, po.id, user)

    refs, skipped = [], []
    for upload, kind in ((barcode_pdf, "barcode_tag"), (tf_pdf, "taffeta")):
        if upload is None or not upload.filename:
            continue
        data, ext, _ = uploads.read_document(upload)
        if ext != ".pdf":
            raise HTTPException(415, f"{kind}: send the PDF from SRM")
        _load_pdf(db, po, kind, data, f"SRM {upload.filename}", refs, skipped)
    if pp_photo is not None and pp_photo.filename:
        data, ext = uploads.read_image(pp_photo)
        refs.append(_pps(po, data, ext, f"PP sample {pp_photo.filename}"))
    if not has_txt and not refs and not skipped:
        raise HTTPException(422, "No files sent")
    return _finish(db, po, created, refs, skipped)


@router.post("/srm-fetch", response_model=SrmImportOut)
def fetch_from_srm(body: SrmFetchIn, db: Session = Depends(get_db), _: User = Depends(require(Role.ADMIN))):
    """Option B (SRM PR #527): give only the PO number - the PO TXT, barcode tag PDF and taffeta PDF come from the
    SRM label API, and the article photo from the article master as the PPS reference when the PO has none.
    The PO TXT must come; a PDF or photo SRM cannot give is reported in 'notes' and the rest is still loaded."""
    release_connection(db)               # the SRM calls below can take a minute: no DB connection held meanwhile
    notes, pdfs = [], []
    with srm_api.client() as client:
        try:
            txt = srm_api.po_txt(client, body.po_number)
        except srm_api.SrmApiError as e:
            raise HTTPException(e.status, str(e)) from e
        fields = srm_files.po_fields(srm_files.parse_po_txt(txt))
        if fields["po_number"] != body.po_number:
            raise HTTPException(502, f"SRM sent the TXT of PO {fields['po_number']} for {body.po_number}")
        for fmt, kind, what in (("pricetag", "barcode_tag", "barcode tag PDF"), ("tft", "taffeta", "taffeta PDF")):
            try:
                pdfs.append((kind, fmt, srm_api.label_pdf(client, body.po_number, fmt)))
            except srm_api.SrmApiError as e:
                notes.append(f"{what}: {e}")
        photo = srm_api.article_photo(client, fields["article_number"], fields["color_name"])

    po, created = _load_po_txt(db, txt, body.vendor_code, body.mc)
    refs, skipped = [], []
    for kind, fmt, pdf in pdfs:
        _load_pdf(db, po, kind, pdf, f"SRM label API {fmt}", refs, skipped)
    if not any(r.kind == "pps" for r in po.references):
        if photo is None:
            notes.append("No article photo in the article master - upload the PP sample photo.")
        else:
            refs.append(_pps(po, photo, ".jpg", "Article photo from the SRM article master"))
    return _finish(db, po, created, refs, skipped, notes)


def _load_po_txt(db: Session, text: str, vendor_code: str, mc: str) -> tuple[PurchaseOrder, bool]:
    """Create or update the PO from the SRM PO TXT. Returns (po, created)."""
    fields = srm_files.po_fields(srm_files.parse_po_txt(text))
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.po_number == fields["po_number"]))
    if po is None:
        if not vendor_code.strip():
            raise HTTPException(422, "New PO: give the vendor code (it is not in the PO file)")
        po = PurchaseOrder(vendor_code=vendor_code.strip(), **(fields | ({"mc": mc.strip()} if mc.strip() else {})))
        db.add(po)
        db.flush()
        return po, True
    _update_from_srm(db, po, fields, vendor_code.strip(), mc.strip())
    db.flush()
    return po, False


def _load_pdf(db: Session, po: PurchaseOrder, kind: str, data: bytes, note: str,
              refs: list[ReferenceAsset], skipped: list[str]) -> None:
    """One SRM label PDF -> one reference image per size page; replaces the earlier PDF of the same kind."""
    pages = srm_files.pdf_pages(data)
    _replace_references(db, po, kind)
    for no, (png, text) in enumerate(pages, 1):
        size = srm_files.size_of_page(text, po.sizes, po.size_codes or {})
        if size is None and len(pages) > 1:
            skipped.append(f"{kind} page {no}")
            continue
        path = storage.save_file(png, f"references/{po.po_number}", ".png")
        refs.append(ReferenceAsset(po_id=po.id, kind=kind, color_name=po.color_name, size=size,
                                   note=f"{note} page {no}", file_path=path))


def _pps(po: PurchaseOrder, data: bytes, ext: str, note: str) -> ReferenceAsset:
    path = storage.save_file(data, f"references/{po.po_number}", ext)
    return ReferenceAsset(po_id=po.id, kind="pps", color_name=po.color_name, size=None, note=note, file_path=path)


def _finish(db: Session, po: PurchaseOrder, created: bool, refs: list[ReferenceAsset], skipped: list[str],
            notes: list[str] | None = None) -> SrmImportOut:
    db.add_all(refs)
    db.flush()
    queued = [sample_features.queue(db, r) for r in refs]   # PP photo: read its features in the background
    db.commit()
    jobs.kick(db, *queued)
    db.refresh(po)
    return SrmImportOut(po=POOut.model_validate(po), created=created, notes=notes or [],
                        references=[ReferenceOut.model_validate(r) for r in refs], skipped_pages=skipped)


def _update_from_srm(db: Session, po: PurchaseOrder, fields: dict, vendor_code: str, mc: str) -> None:
    """Re-loading the PO file: SRM is the source, but sizes / color that inspections use are kept."""
    used = {i.size for i in db.scalars(select(Inspection).where(Inspection.po_id == po.id)).all()}
    if used and fields["color_name"].casefold() != po.color_name.casefold():
        raise HTTPException(409, "PO file has another color than this PO, which already has inspections")
    if used and vendor_code and vendor_code != po.vendor_code:
        raise HTTPException(409, "Cannot change the vendor: this PO already has inspections")
    missing = sorted(used - set(fields["sizes"]))
    if missing:
        raise HTTPException(409, f"PO file has no line for sizes that have inspections: {missing}")
    for key, value in fields.items():
        if key != "po_number":
            setattr(po, key, value)
    if vendor_code:
        po.vendor_code = vendor_code
    if mc:
        po.mc = mc


def _replace_references(db: Session, po: PurchaseOrder, kind: str) -> None:
    """A new SRM file replaces the earlier one of the same kind (rows only - the files stay for the audit trail)."""
    for old in [r for r in po.references if r.kind == kind]:
        db.delete(old)
    db.flush()


@router.get("/{po_id}", response_model=POOut)
def get_po(po_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return get_po_for(db, po_id, user)


@router.patch("/{po_id}", response_model=POOut)
def update_po(po_id: int, body: POUpdate, db: Session = Depends(get_db), user: User = Depends(require(Role.ADMIN))):
    """Correct PO data, norms and tolerances. New values apply to checks captured from now on;
    results already recorded keep the expected value they were judged against."""
    po = get_po_for(db, po_id, user)
    changes = body.model_dump(exclude_unset=True)
    inspections = db.scalars(select(Inspection).where(Inspection.po_id == po.id)).all()
    if inspections:
        # these define which inspections exist and who sees them - changing them would orphan past inspections
        for field in ("vendor_code", "color_name"):
            if field in changes and changes[field] != getattr(po, field):
                raise HTTPException(409, f"Cannot change {field}: this PO already has inspections")
        if "sizes" in changes:
            used = {i.size for i in inspections} - set(changes["sizes"] or [])
            if used:
                raise HTTPException(409, f"Cannot remove sizes that have inspections: {sorted(used)}")
    sizes = changes.get("sizes") or po.sizes
    codes = changes["size_codes"] if changes.get("size_codes") is not None else (po.size_codes or {})
    unknown = set(codes) - set(sizes)
    if unknown:
        raise HTTPException(422, f"size_codes has sizes not on the PO: {sorted(unknown)}")
    for field, value in changes.items():
        if value is None and field not in ("asn_number", "weight_target_g", "weight_tolerance_g",
                                           "gsm_target", "gsm_tolerance"):
            raise HTTPException(422, f"{field} cannot be empty")
        setattr(po, field, value)
    db.commit()
    return po


@router.get("/{po_id}/suppliers", response_model=list[PoSupplierOut])
def list_po_suppliers(po_id: int, db: Session = Depends(get_db),
                      user: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """Supplier code + batch recorded for this PO (checks 17-20 compare the tag on camera with these)."""
    return get_po_for(db, po_id, user).suppliers


@router.put("/{po_id}/suppliers/{category}", response_model=PoSupplierOut)
def set_po_supplier(po_id: int, category: Literal["carton", "pocketing", "zip", "polybag"], body: PoSupplierIn,
                    db: Session = Depends(get_db), user: User = Depends(require(Role.ADMIN))):
    """Record the PO's supplier for one category. Temporary: replaced by a read-only query on the SRM table."""
    po = get_po_for(db, po_id, user)
    row = next((s for s in po.suppliers if s.category == category), None)
    if row is None:
        row = PoSupplier(po_id=po.id, category=category, supplier_code="")
        po.suppliers.append(row)
    row.supplier_code, row.batch_no = body.supplier_code.strip(), body.batch_no.strip()
    db.commit()
    return row


@router.delete("/{po_id}/suppliers/{category}", status_code=204)
def remove_po_supplier(po_id: int, category: str, db: Session = Depends(get_db), user: User = Depends(require(Role.ADMIN))):
    po = get_po_for(db, po_id, user)
    row = next((s for s in po.suppliers if s.category == category), None)
    if row is None:
        raise HTTPException(404, "No supplier recorded for this category")
    po.suppliers.remove(row)
    db.commit()


@router.put("/{po_id}/asn", response_model=POOut)
def set_asn(po_id: int, body: AsnIn, db: Session = Depends(get_db), user: User = Depends(require(Role.ADMIN))):
    """Record the PO's ASN number and shipped quantity (check 14). Temporary until SRM ASN data is linked."""
    po = get_po_for(db, po_id, user)
    po.asn_number = body.asn_number.strip()
    row = next((s for s in po.shipments if s.asn_number == po.asn_number), None)
    if row is None:
        po.shipments.append(AsnShipment(po_id=po.id, asn_number=po.asn_number, shipped_qty=body.shipped_qty))
    else:
        row.shipped_qty = body.shipped_qty
    db.commit()
    return po


@router.get("/{po_id}/references", response_model=list[ReferenceOut])
def list_references(po_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return get_po_for(db, po_id, user).references


@router.post("/{po_id}/references", response_model=ReferenceOut, status_code=201)
def upload_reference(
    po_id: int,
    kind: str = Form(..., description="pps | sealer | main_label | size_label | packing"),
    color_name: str | None = Form(None),
    size: str | None = Form(None),
    note: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.QC, Role.ADMIN)),
):
    # plain `def`: blocking file and DB work runs in FastAPI's thread pool, not on the event loop
    po = get_po_for(db, po_id, user)
    if kind not in REFERENCE_KINDS:
        raise HTTPException(422, f"kind must be one of {list(REFERENCE_KINDS)}")
    data, ext = uploads.read_image(file)   # size / type / pixel checks; extension from the content, not the name
    path = storage.save_file(data, f"references/{po.po_number}", ext)
    ref = ReferenceAsset(po_id=po.id, kind=kind, color_name=(color_name or "").strip() or None,
                         size=(size or "").strip() or None, note=note, file_path=path)
    db.add(ref)
    job = sample_features.queue(db, ref)   # PPS / sealer photo: read its features in the background
    db.commit()
    jobs.kick(db, job)
    return ref


def _reference_for(db: Session, po_id: int, ref_id: int, user: User) -> ReferenceAsset:
    po = get_po_for(db, po_id, user)
    ref = db.get(ReferenceAsset, ref_id)
    if not ref or ref.po_id != po.id:
        raise HTTPException(404, "Reference not found")
    return ref


@router.get("/{po_id}/references/{ref_id}/file")
def reference_file(po_id: int, ref_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """The approved reference photo, so QC / vendor can see what the checks compare against."""
    ref = _reference_for(db, po_id, ref_id, user)
    try:
        data = storage.read_file(ref.file_path)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Reference file missing from storage")
    media = "image/png" if ref.file_path.endswith(".png") else "image/jpeg"
    return Response(data, media_type=media, headers={"Cache-Control": "private, max-age=3600"})


@router.post("/{po_id}/references/{ref_id}/features", response_model=ReferenceOut, status_code=202)
def read_reference_features(po_id: int, ref_id: int, db: Session = Depends(get_db),
                            user: User = Depends(require(Role.QC, Role.ADMIN))):
    """Read the sample photo's features again (e.g. after the AI was switched on, or for an older photo)."""
    ref = _reference_for(db, po_id, ref_id, user)
    job = sample_features.queue(db, ref)
    if job is None:
        raise HTTPException(422, "Features are read only from PP sample / sealer photos")
    db.commit()
    jobs.kick(db, job)
    return ref


@router.delete("/{po_id}/references/{ref_id}", status_code=204)
def delete_reference(po_id: int, ref_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require(Role.QC, Role.ADMIN))):
    """Remove a wrong reference so future checks stop using it. The file is kept on disk for audit:
    results already recorded were judged against it."""
    db.delete(_reference_for(db, po_id, ref_id, user))
    db.commit()
