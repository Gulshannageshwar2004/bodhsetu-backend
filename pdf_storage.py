from sqlalchemy import Column, Integer, String, LargeBinary
from sqlalchemy.orm import Session
from fastapi import UploadFile, Response, HTTPException
from typing import Optional
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import models
from database import engine


# ==========================================
# SUPABASE STORAGE CONFIGURATION
# ==========================================
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "bodhsetu-pdfs").strip()


def is_supabase_configured() -> bool:
    return bool(SUPABASE_URL and SUPABASE_SERVICE_KEY and SUPABASE_BUCKET)


if is_supabase_configured():
    print(f"✅ Supabase PDF Storage enabled (bucket: {SUPABASE_BUCKET})")
else:
    print("ℹ️ Supabase PDF Storage not configured — using PostgreSQL fallback")


class StoredPdf(models.Base):
    __tablename__ = "stored_pdfs"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    file_key = Column(String, unique=True, index=True, nullable=False)  # e.g. book:1, note:5, pyq:2
    data = Column(LargeBinary, nullable=False)
    size_bytes = Column(Integer, default=0)


try:
    StoredPdf.__table__.create(bind=engine, checkfirst=True)
except Exception as e:
    print("StoredPdf Table Sync Warning:", e)


# ==========================================
# SUPABASE STORAGE REST HELPERS (ZERO EXTRA DEPS)
# ==========================================
def _to_storage_path(file_key: str) -> str:
    """
    Converts internal keys like 'book:3', 'note:12', 'pyq:5'
    into clean Supabase object paths: 'book/3.pdf', 'note/12.pdf', 'pyq/5.pdf'.
    (Supabase Storage does not allow ':' in object keys.)
    """
    raw = (file_key or "document").strip()
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        safe_prefix = re.sub(r"[^a-zA-Z0-9_\-]+", "_", prefix).strip("_") or "files"
        safe_rest = re.sub(r"[^a-zA-Z0-9_\-]+", "_", rest).strip("_") or "item"
        return f"{safe_prefix}/{safe_rest}.pdf"
    safe = re.sub(r"[^a-zA-Z0-9_\-/]+", "_", raw).strip("/_") or "document"
    return safe if safe.lower().endswith(".pdf") else f"{safe}.pdf"


def _build_headers(
    content_type: Optional[str] = None,
    extra: Optional[dict] = None,
    force_bearer: bool = False,
) -> dict:
    headers = {"apikey": SUPABASE_SERVICE_KEY}
    # Legacy JWT service_role keys need Authorization: Bearer;
    # new opaque secret keys (sb_secret_...) authenticate via apikey header.
    if force_bearer or (SUPABASE_SERVICE_KEY and not SUPABASE_SERVICE_KEY.startswith("sb_")):
        headers["Authorization"] = f"Bearer {SUPABASE_SERVICE_KEY}"
    if content_type:
        headers["Content-Type"] = content_type
    if extra:
        headers.update(extra)
    return headers


def _supabase_request(
    method: str,
    endpoint: str,
    data: Optional[bytes] = None,
    content_type: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    timeout: int = 45,
) -> tuple[int, bytes]:
    url = f"{SUPABASE_URL}{endpoint}"

    def _send(force_bearer: bool = False) -> tuple[int, bytes]:
        req = urllib.request.Request(
            url=url,
            data=data,
            headers=_build_headers(content_type, extra_headers, force_bearer=force_bearer),
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()

    try:
        return _send(force_bearer=False)
    except urllib.error.HTTPError as err:
        err_body = err.read() if err.fp else b""
        err_text = err_body.decode("utf-8", errors="ignore").lower()
        # Retry once with Authorization: Bearer only if auth header was rejected on sb_secret_ key
        if (
            SUPABASE_SERVICE_KEY.startswith("sb_")
            and err.code in (401, 403)
            and "not_found" not in err_text
        ):
            try:
                return _send(force_bearer=True)
            except urllib.error.HTTPError as err2:
                err2_body = err2.read() if err2.fp else b""
                return err2.code, err2_body
        return err.code, err_body


def _upload_to_supabase(file_key: str, pdf_bytes: bytes) -> bool:
    if not is_supabase_configured():
        return False
    object_path = urllib.parse.quote(_to_storage_path(file_key), safe="/")
    endpoint = f"/storage/v1/object/{SUPABASE_BUCKET}/{object_path}"
    status, body = _supabase_request(
        method="POST",
        endpoint=endpoint,
        data=pdf_bytes,
        content_type="application/pdf",
        extra_headers={
            "x-upsert": "true",
            "cache-control": "3600",
        },
        timeout=60,
    )
    if status in (200, 201):
        print(f"✅ Uploaded PDF to Supabase: {_to_storage_path(file_key)} ({len(pdf_bytes)} bytes)")
        return True
    print(f"⚠️ Supabase upload failed ({status}) for {file_key}: {body.decode('utf-8', errors='ignore')}")
    return False


def _download_from_supabase(file_key: str) -> Optional[bytes]:
    if not is_supabase_configured():
        return None
    object_path = urllib.parse.quote(_to_storage_path(file_key), safe="/")
    endpoint = f"/storage/v1/object/{SUPABASE_BUCKET}/{object_path}"
    status, body = _supabase_request(method="GET", endpoint=endpoint, timeout=45)
    if status == 200 and body:
        return body
    return None


def _exists_in_supabase(file_key: str) -> bool:
    if not is_supabase_configured():
        return False
    object_path = urllib.parse.quote(_to_storage_path(file_key), safe="/")
    endpoint = f"/storage/v1/object/{SUPABASE_BUCKET}/{object_path}"
    status, _ = _supabase_request(method="HEAD", endpoint=endpoint, timeout=15)
    return status == 200


def _delete_from_supabase(file_key: str) -> bool:
    if not is_supabase_configured():
        return False
    object_path = urllib.parse.quote(_to_storage_path(file_key), safe="/")
    endpoint = f"/storage/v1/object/{SUPABASE_BUCKET}/{object_path}"
    status, _ = _supabase_request(method="DELETE", endpoint=endpoint, timeout=20)
    return status in (200, 204, 404)


def create_signed_pdf_url(file_key: str, expires_in: int = 120) -> Optional[str]:
    """Generates a temporary private Signed URL (default 2 minutes) from Supabase Storage."""
    if not is_supabase_configured():
        return None
    object_path = urllib.parse.quote(_to_storage_path(file_key), safe="/")
    endpoint = f"/storage/v1/object/sign/{SUPABASE_BUCKET}/{object_path}"
    payload = json.dumps({"expiresIn": expires_in}).encode("utf-8")
    status, body = _supabase_request(
        method="POST",
        endpoint=endpoint,
        data=payload,
        content_type="application/json",
        timeout=15,
    )
    if status == 200 and body:
        try:
            data = json.loads(body.decode("utf-8"))
            signed_path = data.get("signedURL") or data.get("signedUrl")
            if signed_path:
                if signed_path.startswith("http"):
                    return signed_path
                if not signed_path.startswith("/storage/v1"):
                    signed_path = f"/storage/v1{signed_path}"
                return f"{SUPABASE_URL}{signed_path}"
        except Exception as e:
            print("Signed URL parse warning:", e)
    return None


# ==========================================
# PUBLIC API (100% COMPATIBLE WITH main.py)
# ==========================================
async def validate_and_read_pdf(file: UploadFile, max_mb: int = 45) -> bytes:
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="PDF file missing")

    ext = os.path.splitext(file.filename)[1].strip().lower()
    if ext != ".pdf" and file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    pdf_bytes = await file.read()
    if not pdf_bytes or b"%PDF-" not in pdf_bytes[:1024]:
        raise HTTPException(status_code=400, detail="Invalid or corrupted PDF file")

    if len(pdf_bytes) > max_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"PDF size {max_mb} MB se kam honi chahiye")

    return pdf_bytes


def format_size_mb(num_bytes: int) -> str:
    return f"{round(num_bytes / (1024 * 1024), 2)} MB"


def save_pdf_to_db(db: Session, file_key: str, pdf_bytes: bytes):
    """
    Saves PDF permanently to Supabase private bucket (bodhsetu-pdfs).
    Falls back to PostgreSQL StoredPdf only if Supabase is unavailable.
    """
    if is_supabase_configured():
        try:
            if _upload_to_supabase(file_key, pdf_bytes):
                # Clean up old PostgreSQL binary copy so DB stays lightweight
                try:
                    old_row = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
                    if old_row:
                        db.delete(old_row)
                        db.flush()
                except Exception as cleanup_err:
                    print("Old DB PDF cleanup warning:", cleanup_err)
                return
        except Exception as e:
            print(f"⚠️ Supabase upload exception for {file_key}, falling back to DB:", e)

    existing = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
    if existing:
        existing.data = pdf_bytes
        existing.size_bytes = len(pdf_bytes)
    else:
        db.add(StoredPdf(file_key=file_key, data=pdf_bytes, size_bytes=len(pdf_bytes)))
    db.flush()


def get_pdf_from_db(db: Session, file_key: str) -> Optional[bytes]:
    """
    Reads PDF from Supabase private bucket first.
    If found in legacy PostgreSQL table, serves it AND auto-migrates it to Supabase!
    """
    if is_supabase_configured():
        try:
            cloud_bytes = _download_from_supabase(file_key)
            if cloud_bytes:
                return cloud_bytes
        except Exception as e:
            print(f"⚠️ Supabase download warning for {file_key}:", e)

    row = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
    if row and row.data:
        # Auto-migrate legacy PostgreSQL PDF to Supabase Storage in background
        if is_supabase_configured():
            try:
                _upload_to_supabase(file_key, row.data)
            except Exception as mig_err:
                print(f"Auto-migration warning for {file_key}:", mig_err)
        return row.data
    return None


def pdf_exists_in_db(db: Session, file_key: str) -> bool:
    if is_supabase_configured():
        try:
            if _exists_in_supabase(file_key):
                return True
        except Exception as e:
            print(f"⚠️ Supabase exists check warning for {file_key}:", e)
    return db.query(StoredPdf.id).filter(StoredPdf.file_key == file_key).first() is not None


def delete_pdf_from_db(db: Session, file_key: str):
    if is_supabase_configured():
        try:
            _delete_from_supabase(file_key)
        except Exception as e:
            print(f"⚠️ Supabase delete warning for {file_key}:", e)

    row = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
    if row:
        db.delete(row)


def build_pdf_response(pdf_bytes: bytes, title: str, download: bool = False) -> Response:
    clean_title = re.sub(r"[^a-zA-Z0-9_\- ]+", "", title or "document").strip() or "document"
    disposition = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="{clean_title}.pdf"',
            "Cache-Control": "private, max-age=3600",
        },
    )