from sqlalchemy import Column, Integer, String, LargeBinary
from sqlalchemy.orm import Session
from fastapi import UploadFile, Response, HTTPException
from typing import Optional
import os
import re

import models
from database import engine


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


async def validate_and_read_pdf(file: UploadFile, max_mb: int = 25) -> bytes:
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
    existing = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
    if existing:
        existing.data = pdf_bytes
        existing.size_bytes = len(pdf_bytes)
    else:
        db.add(StoredPdf(file_key=file_key, data=pdf_bytes, size_bytes=len(pdf_bytes)))
    db.flush()


def get_pdf_from_db(db: Session, file_key: str) -> Optional[bytes]:
    row = db.query(StoredPdf).filter(StoredPdf.file_key == file_key).first()
    return row.data if row else None


def pdf_exists_in_db(db: Session, file_key: str) -> bool:
    return db.query(StoredPdf.id).filter(StoredPdf.file_key == file_key).first() is not None


def delete_pdf_from_db(db: Session, file_key: str):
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