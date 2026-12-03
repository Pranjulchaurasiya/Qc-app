"""Option B of 'prepare the PO from SRM': fetch the PO's files from the SRM label API instead of uploading them.

SRM side: download-po-barcode, action "labels" with the QC app's own server key (header X-Label-Api-Key,
SRM secret QC_APP_LABEL_KEY) - SRM PR #527. Read-only: nothing is written to SRM or SAP.
  format "potxt"    -> {ok, results: [{po_number, ok, line_count, txt_base64}]}   (the same TXT as "Download PO")
  format "pricetag" -> {ok, status: "done", url}   barcode / price tag PDF on files.v2retail.net
  format "tft"      -> {ok, status: "done", url}   taffeta (TF) PDF on files.v2retail.net
Errors: 401 unauthorized, 429 rate_limited (30 a minute), 503 not_configured, 400 bad_request.
The approved-sample photo comes from the article master CDN (cleared for QC reference use, 2026-12-03).
"""
import base64
import re
from urllib.parse import quote

import httpx

from app.core.config import settings

PDF_HOST = "files.v2retail.net"          # label PDFs are only downloaded from here
ARTICLE_CDN = "https://articlemaster.v2retail.net"
MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_IMAGE_BYTES = 15 * 1024 * 1024


class SrmApiError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


_MESSAGES = {
    401: "SRM refused the QC app key (wrong or missing SRM_LABEL_API_KEY).",
    429: "SRM allows 30 requests a minute - wait a minute and try again.",
    503: "The SRM label API is not switched on yet (no key set on the SRM side).",
}


def configured() -> bool:
    return bool(settings.srm_label_api_url.strip() and settings.srm_label_api_key.strip())


def client() -> httpx.Client:
    return httpx.Client(timeout=settings.srm_api_timeout_s, follow_redirects=False)


def _call(client: httpx.Client, body: dict) -> dict:
    if not configured():
        raise SrmApiError("SRM label API is not set up here: set SRM_LABEL_API_URL and SRM_LABEL_API_KEY in .env", 503)
    try:
        r = client.post(settings.srm_label_api_url.strip(), json=body,
                        headers={"X-Label-Api-Key": settings.srm_label_api_key.strip()})
    except httpx.HTTPError as e:
        raise SrmApiError(f"SRM could not be reached ({type(e).__name__}) - try again in a few minutes.") from e
    try:
        out = r.json()
    except ValueError:
        out = {}
    if r.status_code in _MESSAGES:
        raise SrmApiError(_MESSAGES[r.status_code], 503 if r.status_code == 503 else 502)
    if r.status_code >= 400 or not isinstance(out, dict):
        raise SrmApiError(f"SRM: {out.get('error') if isinstance(out, dict) else ''} (HTTP {r.status_code})".strip())
    return out


def po_txt(client: httpx.Client, po_number: str) -> str:
    out = _call(client, {"action": "labels", "po_numbers": [po_number], "format": "potxt"})
    res = next((x for x in out.get("results") or [] if str(x.get("po_number")) == po_number), None)
    if not res or not res.get("ok") or not res.get("txt_base64"):
        raise SrmApiError(f"SRM has no PO TXT for {po_number}: {(res or {}).get('error') or 'no answer'}", 404)
    return base64.b64decode(res["txt_base64"]).decode("utf-8", errors="replace")


def label_pdf(client: httpx.Client, po_number: str, fmt: str) -> bytes:
    """fmt "pricetag" (barcode tag) or "tft" (taffeta). One PO is answered in the same call (no job)."""
    out = _call(client, {"action": "labels", "po_numbers": [po_number], "format": fmt})
    url = out.get("url") or ""
    if not out.get("ok") or not url:
        raise SrmApiError(f"SRM made no {fmt} PDF for {po_number}: {out.get('error') or out.get('status') or 'no link'}", 404)
    if httpx.URL(url).scheme != "https" or httpx.URL(url).host != PDF_HOST:
        raise SrmApiError(f"SRM sent a {fmt} link outside {PDF_HOST} - not downloaded.")
    return _download(client, url, MAX_PDF_BYTES, f"{fmt} PDF")


def article_photo(client: httpx.Client, article_number: str, color_name: str) -> bytes | None:
    """The article's photo, as SRM shows it: {10-digit generic article}-{COLOR}.jpg, else {article}.jpg."""
    digits = re.sub(r"\D", "", article_number or "")
    if not digits:
        return None
    art10 = digits[:10].rjust(10, "0")
    names = [f"{art10}-{color_name.strip().upper()}.jpg"] if color_name.strip() and color_name.upper() != "NA" else []
    for name in names + [f"{art10}.jpg"]:
        try:
            r = client.get(f"{ARTICLE_CDN}/{quote(name)}")
        except httpx.HTTPError:
            return None
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and len(r.content) <= MAX_IMAGE_BYTES:
            return r.content
    return None


def _download(client: httpx.Client, url: str, limit: int, what: str) -> bytes:
    try:
        with client.stream("GET", url) as r:
            if r.status_code != 200:
                raise SrmApiError(f"{what} could not be downloaded (HTTP {r.status_code}).")
            data = bytearray()
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > limit:
                    raise SrmApiError(f"{what} is larger than {limit // (1024 * 1024)} MB.")
            return bytes(data)
    except httpx.HTTPError as e:
        raise SrmApiError(f"{what} could not be downloaded ({type(e).__name__}).") from e
