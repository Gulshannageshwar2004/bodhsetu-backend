from fastapi import FastAPI, Depends, File, UploadFile, Request, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, FileResponse, Response
from sqlalchemy.orm import Session
from sqlalchemy import text, func, Column, Integer, String, Boolean, DateTime, or_, literal
from sqlalchemy.orm.attributes import flag_modified
from starlette.middleware.sessions import SessionMiddleware
from authlib.integrations.starlette_client import OAuth
from creators import create_creators_router, init_creator_tables
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode, urlparse
from typing import Optional, Dict, List
from pydantic import BaseModel
import pdf_storage
import engagement
import shutil
import os
import re
import uuid
import razorpay
import hmac, hashlib, base64, json, time, secrets

import models
from database import engine, get_db

load_dotenv()

ADMIN_SECRET_PATH = os.getenv("ADMIN_SECRET_PATH", "admin").strip().strip("/")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "gulasanak094@gmail.com").strip().lower()
BACKEND_URL = os.getenv("BACKEND_URL", "https://bodhsetu-backend.onrender.com").rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://www.bodhsetu.in").rstrip("/")

YEARLY_PREMIUM_PRICE = 499
DEFAULT_HD_NOTE_PRICE = 19

# Seasonal Offer Config (IST) — Auto-reverts to YEARLY_PREMIUM_PRICE after end time
IST_TZ = timezone(timedelta(hours=5, minutes=30))
YEARLY_OFFER_LABEL = "New Year Offer"
YEARLY_OFFER_DISCOUNT_PERCENT = 40
YEARLY_OFFER_PRICE = 299
YEARLY_OFFER_START_IST = datetime(2026, 12, 19, 0, 0, 0, tzinfo=IST_TZ)
YEARLY_OFFER_END_IST = datetime(2027, 1, 22, 23, 59, 59, tzinfo=IST_TZ)


def get_yearly_pricing_state() -> dict:
    now_ist = datetime.now(IST_TZ)
    is_offer_active = YEARLY_OFFER_START_IST <= now_ist <= YEARLY_OFFER_END_IST
    active_price = YEARLY_OFFER_PRICE if is_offer_active else YEARLY_PREMIUM_PRICE
    return {
        "base_price": YEARLY_PREMIUM_PRICE,
        "active_price": active_price,
        "discount_percent": YEARLY_OFFER_DISCOUNT_PERCENT if is_offer_active else 0,
        "savings": YEARLY_PREMIUM_PRICE - active_price,
        "is_offer_active": is_offer_active,
        "offer_label": YEARLY_OFFER_LABEL if is_offer_active else None,
        "valid_until_iso": YEARLY_OFFER_END_IST.isoformat() if is_offer_active else None,
        "valid_until_display": "22 Jan" if is_offer_active else None,
    }


def get_active_yearly_price() -> int:
    return int(get_yearly_pricing_state()["active_price"])


# ==========================================
# 0. Database Models & Safe Column Sync
# ==========================================
class PyqFile(models.Base):
    __tablename__ = "pyq_files"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    state_code = Column(String, index=True, nullable=False)
    college_id = Column(String, index=True, nullable=False)
    branch = Column(String, index=True, nullable=False)
    semester = Column(String, index=True, nullable=False)
    exam_year = Column(String, default="")
    subject_code = Column(String, default="")
    file_path = Column(String, nullable=False)
    file_size = Column(String, default="PDF")
    uploaded_by = Column(String, default="")


class TeamMember(models.Base):
    __tablename__ = "team_members"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="pyq_uploader", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class TeamInvite(models.Base):
    __tablename__ = "team_invites"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String, unique=True, index=True, nullable=False)
    label = Column(String, default="")
    invited_email = Column(String, default="")
    role = Column(String, default="pyq_uploader", nullable=False)
    is_used = Column(Boolean, default=False, nullable=False)
    is_revoked = Column(Boolean, default=False, nullable=False)
    used_by_email = Column(String, default="")
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


models.Base.metadata.create_all(bind=engine)

try:
    with engine.begin() as conn:
        tbl = models.BookFile.__tablename__
        conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS author VARCHAR DEFAULT ''"))
        conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS description TEXT DEFAULT ''"))
except Exception as e:
    print("BookFile column sync warning:", e)

try:
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS profile_image VARCHAR;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_premium BOOLEAN DEFAULT FALSE;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_plan VARCHAR DEFAULT 'Free User';"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS premium_expires_at TIMESTAMP;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS reward_points INTEGER DEFAULT 0;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS downloads_count INTEGER DEFAULT 0;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS purchased_items JSON DEFAULT '[]'::json;"))
        conn.execute(text(f"ALTER TABLE {models.Note.__tablename__} ADD COLUMN IF NOT EXISTS price INTEGER DEFAULT 0;"))
        conn.execute(text(f"ALTER TABLE {models.Note.__tablename__} ADD COLUMN IF NOT EXISTS thumbnail_path TEXT;"))
        conn.execute(text("ALTER TABLE pyq_files ADD COLUMN IF NOT EXISTS uploaded_by VARCHAR DEFAULT '';"))
        conn.execute(text("ALTER TABLE team_members ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMP;"))
except Exception as e:
    print("DB Column Sync Warning:", e)

# Ensure thumbnail, profile image, and multi-branch columns can store full values on PostgreSQL
for tbl, col in [
    (models.BookFile.__tablename__, "thumbnail_path"),
    (models.Note.__tablename__, "thumbnail_path"),
    (models.User.__tablename__, "profile_image"),
    (models.Note.__tablename__, "branch"),
    (PyqFile.__tablename__, "branch"),
]:
    try:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {tbl} ALTER COLUMN {col} TYPE TEXT;"))
    except Exception:
        pass

app = FastAPI(title="BodhSetu API")

# ==========================================
# 1. Middlewares (CORS & Session)
# ==========================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://bodhsetu.in",
        "https://www.bodhsetu.in",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(engagement.router)

app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "bodhsetu-super-secret-session-key")
)

# ==========================================
# 2. Directory Setup, Security & File Helpers
# ==========================================
UPLOAD_DIR = "static/uploads/profiles"
NOTES_DIR = "static/uploads/notes"
BRANCH_NOTES_DIR = "static/uploads/branch_notes"
BOOKS_PDF_DIR = "static/uploads/books/pdfs"
BOOKS_THUMB_DIR = "static/uploads/books/thumbnails"
BRANCH_NOTES_THUMB_DIR = "static/uploads/branch_notes/thumbnails"
PRIVATE_PREMIUM_DIR = "private_uploads/premium_notes"
PYQ_DIR = "static/uploads/pyqs"

for folder in [
    UPLOAD_DIR,
    NOTES_DIR,
    BRANCH_NOTES_DIR,
    BOOKS_PDF_DIR,
    BOOKS_THUMB_DIR,
    BRANCH_NOTES_THUMB_DIR,
    PRIVATE_PREMIUM_DIR,
    PYQ_DIR,
]:
    os.makedirs(folder, exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")

AUTH_SECRET = os.getenv("AUTH_SECRET") or os.getenv("SESSION_SECRET", "bodhsetu-super-secret-session-key")

# Brute-force rate limiter for /api/admin/login & /api/admin/invite/accept
ADMIN_LOGIN_ATTEMPTS: Dict[str, List[float]] = {}
MAX_ADMIN_LOGIN_ATTEMPTS = 5
ADMIN_LOGIN_WINDOW_SECONDS = 900  # 15 minutes


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_admin_rate_limit(ip: str):
    now = time.time()
    recent = [ts for ts in ADMIN_LOGIN_ATTEMPTS.get(ip, []) if now - ts < ADMIN_LOGIN_WINDOW_SECONDS]
    ADMIN_LOGIN_ATTEMPTS[ip] = recent
    if len(recent) >= MAX_ADMIN_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Bahut zyada galat attempts. 15 minute baad dobara try karein."
        )


def record_failed_admin_login(ip: str):
    now = time.time()
    recent = [ts for ts in ADMIN_LOGIN_ATTEMPTS.get(ip, []) if now - ts < ADMIN_LOGIN_WINDOW_SECONDS]
    recent.append(now)
    ADMIN_LOGIN_ATTEMPTS[ip] = recent


def clear_admin_login_attempts(ip: str):
    ADMIN_LOGIN_ATTEMPTS.pop(ip, None)


ALLOWED_FRONTEND_ORIGINS = {
    "https://bodhsetu.in",
    "https://www.bodhsetu.in",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
}


def get_safe_frontend_origin(request: Request) -> str:
    candidate = request.query_params.get("origin") or request.headers.get("referer") or ""
    if candidate:
        parsed = urlparse(candidate)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
            if origin in ALLOWED_FRONTEND_ORIGINS:
                return origin
    return FRONTEND_URL


# --- Student Auth Tokens (Strictly Isolated from Staff Tokens) ---
def create_auth_token(email: str) -> str:
    payload = {
        "email": email.strip().lower(),
        "role": "user",
        "exp": int(time.time()) + (60 * 60 * 24 * 30),  # 30 days valid
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_auth_token(token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    try:
        payload_b64, signature = token.split(".", 1)
        expected_sig = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
        if payload.get("exp", 0) < int(time.time()):
            return None
        # Block staff/pyq_uploader tokens from impersonating student/creator OAuth sessions
        if payload.get("role") not in (None, "user"):
            return None
        return (payload.get("email") or "").strip().lower() or None
    except Exception:
        return None


def get_verified_email(request: Request, query_token: Optional[str] = None) -> Optional[str]:
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    if not token and query_token:
        token = query_token.strip()
    return verify_auth_token(token)


# --- Dedicated Admin & Staff Auth Tokens ---
def create_admin_token(email: str) -> str:
    payload = {
        "email": email.strip().lower(),
        "role": "admin",
        "exp": int(time.time()) + (60 * 60 * 24 * 7),  # 7 days valid
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_admin_token(token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    try:
        payload_b64, signature = token.split(".", 1)
        expected_sig = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
        if payload.get("exp", 0) < int(time.time()):
            return None
        if payload.get("role") != "admin":
            return None
        email = (payload.get("email") or "").strip().lower()
        return email if email == ADMIN_EMAIL else None
    except Exception:
        return None


def verify_admin(request: Request) -> str:
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    verified_admin_email = verify_admin_token(token)
    if not verified_admin_email:
        raise HTTPException(status_code=403, detail="Unauthorized: Dedicated Admin login required")
    return verified_admin_email


def get_staff_admin_email(request: Request) -> Optional[str]:
    """Non-throwing verifier for Super Admin Console tokens (strictly blocks pyq_uploader)."""
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    return verify_admin_token(token)


def hash_member_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_member_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    try:
        salt, expected_hex = stored_hash.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def create_member_token(email: str, role: str = "pyq_uploader") -> str:
    payload = {
        "email": email.strip().lower(),
        "role": role,
        "exp": int(time.time()) + (60 * 60 * 24 * 7),  # 7 days valid
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}"


def decode_staff_token(token: Optional[str]) -> Optional[dict]:
    if not token or "." not in token:
        return None
    try:
        payload_b64, signature = token.split(".", 1)
        expected_sig = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
        if payload.get("exp", 0) < int(time.time()):
            return None
        role = payload.get("role")
        email = (payload.get("email") or "").strip().lower()
        if role == "admin" and email == ADMIN_EMAIL:
            return {"email": email, "role": "admin", "name": "Admin"}
        if role == "pyq_uploader" and email:
            return {"email": email, "role": "pyq_uploader"}
        return None
    except Exception:
        return None


def verify_pyq_staff(request: Request, db: Session) -> dict:
    """Allows Main Admin OR an Active PYQ Member (instant kill-switch via live DB check)."""
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    staff = decode_staff_token(token)
    if not staff:
        raise HTTPException(status_code=403, detail="Unauthorized: Staff login required")
    if staff["role"] == "admin":
        return staff

    member = db.query(TeamMember).filter(
        func.lower(TeamMember.email) == staff["email"],
        TeamMember.is_active == True,
    ).first()
    if not member:
        raise HTTPException(status_code=403, detail="Account disabled or removed by Admin.")
    return {"email": member.email, "role": member.role, "name": member.name}


def get_user_by_email(db: Session, email: Optional[str]):
    if not email:
        return None
    return db.query(models.User).filter(
        func.lower(models.User.email) == email.strip().lower()
    ).first()


def get_user_premium_expiry(db: Session, user_id: int) -> Optional[datetime]:
    try:
        row = db.execute(
            text("SELECT premium_expires_at FROM users WHERE id = :uid"),
            {"uid": user_id}
        ).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def user_has_active_premium(db: Session, user: Optional[models.User]) -> bool:
    if not user:
        return False
    plan = (getattr(user, "subscription_plan", "") or "").strip().lower()
    is_prem = bool(getattr(user, "is_premium", False)) or ("premium" in plan)
    if not is_prem:
        return False
    expires_at = get_user_premium_expiry(db, user.id)
    if expires_at and expires_at < datetime.utcnow():
        return False
    return True


def serialize_branch_note(note: models.Note) -> dict:
    is_prem = bool(getattr(note, "is_premium", False))
    raw_price = getattr(note, "price", 0) or 0
    return {
        "id": note.id,
        "title": note.title,
        "branch": note.branch,
        "is_premium": is_prem,
        "pages": getattr(note, "pages", 0),
        "price": raw_price if (is_prem and raw_price > 0) else (DEFAULT_HD_NOTE_PRICE if is_prem else 0),
        "file_size": getattr(note, "file_size", "PDF"),
        "thumbnail_path": getattr(note, "thumbnail_path", None),
        # Hide direct PDF link for premium notes so Inspect/Network tab cannot leak it
        "pdf_link": None if is_prem else getattr(note, "pdf_link", None),
    }


def serialize_pyq(p: PyqFile, include_uploader: bool = False) -> dict:
    data = {
        "id": p.id,
        "title": p.title,
        "state_code": p.state_code,
        "college_id": p.college_id,
        "branch": p.branch,
        "semester": p.semester,
        "exam_year": p.exam_year or "",
        "subject_code": p.subject_code or "",
        "file_path": p.file_path,
        "file_size": p.file_size or "PDF",
        "price": 0,  # PYQs are always 100% Free
    }
    if include_uploader:
        data["uploaded_by"] = getattr(p, "uploaded_by", "") or "Admin"
    return data


def safe_remove_file(path: Optional[str]):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def is_valid_pdf_upload(file: UploadFile) -> bool:
    if not file or not file.filename:
        return False
    ext = os.path.splitext(file.filename)[1].strip().lower()
    if ext != ".pdf" and file.content_type != "application/pdf":
        return False
    try:
        pos = file.file.tell()
        header = file.file.read(1024)
        file.file.seek(pos)
        return b"%PDF-" in header
    except Exception:
        return ext == ".pdf"


async def _save_thumbnail_permanent(
    thumbnail: UploadFile,
    fallback_dir: str,
    url_subpath: str
) -> str:
    thumb_ext = os.path.splitext(thumbnail.filename or "")[1].strip().lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    if thumb_ext not in mime_map:
        thumb_ext = ".jpg"

    thumb_bytes = await thumbnail.read()

    # Save images <= 2 MB directly in PostgreSQL as Base64 so Render redeploys never wipe them
    if thumb_bytes and len(thumb_bytes) <= 2 * 1024 * 1024:
        b64 = base64.b64encode(thumb_bytes).decode("utf-8")
        return f"data:{mime_map[thumb_ext]};base64,{b64}"

    os.makedirs(fallback_dir, exist_ok=True)
    new_thumb_name = f"{uuid.uuid4()}{thumb_ext}"
    thumb_path = os.path.join(fallback_dir, new_thumb_name)
    with open(thumb_path, "wb") as buffer:
        buffer.write(thumb_bytes)
    return f"{BACKEND_URL}/static/uploads/{url_subpath}/{new_thumb_name}"


def _local_file_exists(url_or_ref: Optional[str]) -> bool:
    if not url_or_ref:
        return False
    ref = url_or_ref.strip()
    if ref.startswith("private:db:"):
        return True
    if ref.startswith("private:"):
        fname = os.path.basename(ref.replace("private:", "", 1))
        return bool(fname) and os.path.exists(os.path.join(PRIVATE_PREMIUM_DIR, fname))
    if "/static/uploads/books/pdfs/" in ref:
        return os.path.exists(os.path.join(BOOKS_PDF_DIR, os.path.basename(ref)))
    if "/static/uploads/branch_notes/" in ref:
        return os.path.exists(os.path.join(BRANCH_NOTES_DIR, os.path.basename(ref)))
    if "/static/uploads/notes/" in ref:
        return os.path.exists(os.path.join(NOTES_DIR, os.path.basename(ref)))
    if "/static/uploads/pyqs/" in ref:
        return os.path.exists(os.path.join(PYQ_DIR, os.path.basename(ref)))
    return ref.startswith("http://") or ref.startswith("https://")


def resolve_download_item(db: Session, item: dict) -> dict:
    """Har Recent Download ka latest status (available / deleted / updated) aur fresh PDF link check karega."""
    enriched = dict(item)
    raw_title = (enriched.get("title") or "").strip()
    note_id = enriched.get("note_id")

    clean_title = re.sub(r"\.pdf$", "", raw_title, flags=re.IGNORECASE).strip()
    candidates = [raw_title.lower()] if raw_title else []
    if clean_title and clean_title.lower() != raw_title.lower():
        candidates.append(clean_title.lower())

    try:
        # 1. Branch Notes check (ID se ya Title se)
        note = None
        if note_id is not None:
            note = db.query(models.Note).filter(models.Note.id == note_id).first()
        if not note and candidates:
            note = db.query(models.Note).filter(func.lower(models.Note.title).in_(candidates)).first()

        if note:
            is_prem = bool(getattr(note, "is_premium", False))
            pdf_ref = getattr(note, "pdf_link", "") or ""
            enriched["note_id"] = note.id
            enriched["is_premium"] = is_prem
            if _local_file_exists(pdf_ref):
                enriched["url"] = (
                    f"{BACKEND_URL}/api/branch-notes/download/{note.id}"
                    if is_prem
                    else (pdf_ref or f"{BACKEND_URL}/api/branch-notes/download/{note.id}")
                )
                enriched["status"] = "available"
            else:
                enriched["url"] = ""
                enriched["status"] = "updated"
            return enriched

        # 2. Books Library check
        if candidates:
            book = db.query(models.BookFile).filter(func.lower(models.BookFile.title).in_(candidates)).first()
            if book:
                book_ref = getattr(book, "file_path", "") or ""
                enriched["is_premium"] = False
                if _local_file_exists(book_ref):
                    enriched["url"] = book_ref
                    enriched["status"] = "available"
                else:
                    enriched["url"] = ""
                    enriched["status"] = "updated"
                return enriched

            # 3. Old Subject NoteFiles check
            old_note = db.query(models.NoteFile).filter(func.lower(models.NoteFile.title).in_(candidates)).first()
            if old_note:
                old_ref = getattr(old_note, "file_path", "") or ""
                enriched["is_premium"] = False
                if _local_file_exists(old_ref):
                    enriched["url"] = old_ref
                    enriched["status"] = "available"
                else:
                    enriched["url"] = ""
                    enriched["status"] = "updated"
                return enriched

            # 4. PYQ Papers check
            pyq_item = db.query(PyqFile).filter(func.lower(PyqFile.title).in_(candidates)).first()
            if pyq_item:
                pyq_ref = getattr(pyq_item, "file_path", "") or ""
                enriched["is_premium"] = False
                if _local_file_exists(pyq_ref):
                    enriched["url"] = pyq_ref
                    enriched["status"] = "available"
                else:
                    enriched["url"] = ""
                    enriched["status"] = "updated"
                return enriched

        # Database mein nahi mila = Admin ne delete kar diya hai
        enriched["url"] = ""
        enriched["status"] = "deleted"
        return enriched
    except Exception:
        return enriched


# ==========================================
# 3. OAuth Setup (Google & Facebook)
# ==========================================
oauth = OAuth()

oauth.register(
    name="google",
    client_id=os.getenv("GOOGLE_CLIENT_ID"),
    client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile", "timeout": 30.0}
)

oauth.register(
    name="facebook",
    client_id=os.getenv("FACEBOOK_CLIENT_ID"),
    client_secret=os.getenv("FACEBOOK_CLIENT_SECRET"),
    api_base_url="https://graph.facebook.com/v12.0/",
    access_token_url="https://graph.facebook.com/v12.0/oauth/access_token",
    authorize_url="https://www.facebook.com/v12.0/dialog/oauth",
    client_kwargs={"scope": "email public_profile"}
)


# ==========================================
# 4. API Routes (Auth, Users & Profile)
# ==========================================
@app.get("/")
def read_root():
    return {"status": "Success", "message": "BodhSetu Secure PostgreSQL Backend is Live!"}


@app.get("/api/auth/google/login")
async def google_login(request: Request):
    request.session["post_login_origin"] = get_safe_frontend_origin(request)
    redirect_uri = f"{BACKEND_URL}/api/auth/google/callback"
    return await oauth.google.authorize_redirect(request, redirect_uri, prompt="select_account")


@app.get("/api/auth/google/callback")
async def google_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.google.authorize_access_token(request)
        user_info = token.get("userinfo") or {}
        raw_email = user_info.get("email")
        email = raw_email.strip().lower() if raw_email else None
        name = (user_info.get("name") or (email.split("@")[0] if email else "User")).strip()

        display_name = name
        if email:
            existing_user = get_user_by_email(db, email)
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()
            else:
                if not existing_user.name or existing_user.name.strip().lower() == "guest user":
                    existing_user.name = name
                    db.commit()
                    display_name = name
                else:
                    display_name = existing_user.name

        auth_token = create_auth_token(email) if email else ""
        target_origin = request.session.pop("post_login_origin", FRONTEND_URL)
        if target_origin not in ALLOWED_FRONTEND_ORIGINS:
            target_origin = FRONTEND_URL

        qs = urlencode({
            "login": "success",
            "email": email or "",
            "name": display_name,
            "token": auth_token,
        })
        return RedirectResponse(url=f"{target_origin}/?{qs}")
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/auth/facebook/login")
async def facebook_login(request: Request):
    request.session["post_login_origin"] = get_safe_frontend_origin(request)
    redirect_uri = f"{BACKEND_URL}/api/auth/facebook/callback"
    return await oauth.facebook.authorize_redirect(request, redirect_uri)


@app.get("/api/auth/facebook/callback")
async def facebook_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.facebook.authorize_access_token(request)
        resp = await oauth.facebook.get("me?fields=id,name,email,picture", token=token)
        user_info = resp.json()
        raw_email = user_info.get("email")
        email = raw_email.strip().lower() if raw_email else None
        name = (user_info.get("name") or (email.split("@")[0] if email else "User")).strip()

        display_name = name
        if email:
            existing_user = get_user_by_email(db, email)
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()
            else:
                if not existing_user.name or existing_user.name.strip().lower() == "guest user":
                    existing_user.name = name
                    db.commit()
                    display_name = name
                else:
                    display_name = existing_user.name

        auth_token = create_auth_token(email) if email else ""
        target_origin = request.session.pop("post_login_origin", FRONTEND_URL)
        if target_origin not in ALLOWED_FRONTEND_ORIGINS:
            target_origin = FRONTEND_URL

        qs = urlencode({
            "login": "success",
            "email": email or "",
            "name": display_name,
            "token": auth_token,
        })
        return RedirectResponse(url=f"{target_origin}/?{qs}")
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/auth/me")
def get_current_user_auth(request: Request, db: Session = Depends(get_db)):
    verified_email = get_verified_email(request)
    if not verified_email:
        return {
            "authenticated": False,
            "email": None,
            "is_admin": False,
            "is_creator": False,
            "creator_handle": None,
        }

    from creators import Creator

    clean_email = verified_email.strip().lower()
    creator = (
        db.query(Creator)
        .filter(
            func.lower(Creator.user_email) == clean_email,
            Creator.status != "suspended",
        )
        .first()
    )

    return {
        "authenticated": True,
        "email": verified_email,
        "is_admin": clean_email == (ADMIN_EMAIL or "").strip().lower(),
        "is_creator": creator is not None,
        "creator_handle": creator.handle if creator else None,
    }


@app.post("/api/upload-profile/")
async def upload_profile_image(
    file: UploadFile = File(...),
    email: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    image_url = await _save_thumbnail_permanent(file, UPLOAD_DIR, "profiles")

    if email:
        user = get_user_by_email(db, email)
        if user:
            try:
                db.execute(
                    text("UPDATE users SET profile_image = :img WHERE id = :uid"),
                    {"img": image_url, "uid": user.id}
                )
                db.commit()
            except Exception:
                db.rollback()

    return {"message": "Upload successful", "image_url": image_url}


# ======= DATABASE PROFILE, STATS & UPGRADE LOGIC =======
@app.get("/api/user/profile/")
def get_user_profile(email: str = None, db: Session = Depends(get_db)):
    if not email:
        return {"error": "Email is required"}

    user = get_user_by_email(db, email)
    if not user:
        return {"error": "User not found"}

    active_premium = user_has_active_premium(db, user)
    expires_at = get_user_premium_expiry(db, user.id)
    plan = (getattr(user, "subscription_plan", None) or "Free User") if active_premium else "Free User"
    downloads = getattr(user, "downloads_count", 0) or 0

    if active_premium:
        validity_text = f"Valid till {expires_at.strftime('%d %b %Y')}" if expires_at else "1 Year Access"
    else:
        validity_text = "Free Access (Books & Short Notes)"

    raw_items = getattr(user, "purchased_items", []) or []
    enriched_items = [
        resolve_download_item(db, item) if isinstance(item, dict) else item
        for item in raw_items
    ]

    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "is_premium": active_premium,
        "profile_image": getattr(user, "profile_image", None),
        "subscription": {
            "plan": plan,
            "validity": validity_text
        },
        "stats": {
            "downloads": downloads,
            "reviews": 0,
            "points": downloads * 10
        },
        "purchased_notes": enriched_items
    }


class DownloadRequest(BaseModel):
    email: str
    title: str
    size: str
    type: str
    url: Optional[str] = None
    file_url: Optional[str] = None
    file_path: Optional[str] = None
    note_id: Optional[int] = None
    is_premium: Optional[bool] = False


@app.post("/api/user/record-download/")
async def record_download(data: DownloadRequest, db: Session = Depends(get_db)):
    user = get_user_by_email(db, data.email)
    if not user:
        return {"error": "User not found"}

    try:
        current_count = getattr(user, "downloads_count", 0) or 0
        user.downloads_count = current_count + 1

        resolved_url = (data.url or data.file_url or data.file_path or "").strip() or None
        current_items = list(getattr(user, "purchased_items", []) or [])
        norm_title = data.title.strip().lower()

        existing_idx = next(
            (
                idx for idx, item in enumerate(current_items)
                if isinstance(item, dict) and (item.get("title") or "").strip().lower() == norm_title
            ),
            None
        )

        now_str = datetime.now().strftime("%I:%M %p, %d %b")

        if existing_idx is not None:
            existing_item = dict(current_items.pop(existing_idx))
            existing_item["time"] = now_str
            if data.size:
                existing_item["size"] = data.size
            if resolved_url:
                existing_item["url"] = resolved_url
            if data.note_id is not None:
                existing_item["note_id"] = data.note_id
            if data.is_premium:
                existing_item["is_premium"] = True
            updated_items = [existing_item] + current_items
        else:
            new_item = {
                "title": data.title.strip(),
                "size": data.size,
                "time": now_str,
                "type": data.type,
            }
            if resolved_url:
                new_item["url"] = resolved_url
            if data.note_id is not None:
                new_item["note_id"] = data.note_id
            if data.is_premium:
                new_item["is_premium"] = True
            updated_items = [new_item] + current_items

        user.purchased_items = updated_items
        flag_modified(user, "purchased_items")

        db.commit()
        db.refresh(user)

        log_analytics_event(
            db=db,
            event_type="download",
            page_path="/download",
            item_title=data.title,
            category=data.type,
            user_email=data.email,
        )
        return {"message": "Download recorded successfully", "new_count": user.downloads_count}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


@app.post("/api/user/upgrade-premium/")
def upgrade_user_premium(request: Request, email: str = None, db: Session = Depends(get_db)):
    verify_admin(request)
    if not email:
        return {"error": "Email required"}
    user = get_user_by_email(db, email)
    if user:
        try:
            expires_at = datetime.utcnow() + timedelta(days=365)
            db.execute(
                text(
                    "UPDATE users SET subscription_plan = 'Yearly Premium Plan', "
                    "is_premium = TRUE, premium_expires_at = :exp WHERE id = :uid"
                ),
                {"uid": user.id, "exp": expires_at}
            )
            db.commit()
            return {"message": "Yearly Premium Activated in Database!"}
        except Exception as e:
            db.rollback()
            return {"error": str(e)}
    return {"error": "User not found"}


@app.post("/api/user/update-name/")
async def update_user_name(email: str = None, new_name: str = None, db: Session = Depends(get_db)):
    if not email or not new_name:
        return {"error": "Email and new name required"}
    clean_name = new_name.strip()[:80]
    if not clean_name:
        return {"error": "Valid name required"}
    user = get_user_by_email(db, email)
    if user:
        user.name = clean_name
        db.commit()
        return {"message": "Name updated successfully"}
    return {"error": "User not found"}


# ==========================================
# 5. Admin OLD PDF Upload & Delete Route
# ==========================================
@app.post("/api/admin/upload-note/")
async def admin_upload_note(
    request: Request,
    title: str = Form(...),
    subject: str = Form(...),
    category: str = Form(...),
    price: int = Form(...),
    admin_email: Optional[str] = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    if not is_valid_pdf_upload(file):
        return {"error": "Only valid PDF files are allowed"}

    new_filename = f"{uuid.uuid4()}.pdf"
    file_path = os.path.join(NOTES_DIR, new_filename)

    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_size_mb = f"{round(os.path.getsize(file_path) / (1024 * 1024), 2)} MB"

    new_note = models.NoteFile(
        title=title.strip(),
        subject=subject,
        category=category,
        file_path=f"{BACKEND_URL}/static/uploads/notes/{new_filename}",
        file_size=file_size_mb,
        price=price
    )
    db.add(new_note)
    db.commit()
    db.refresh(new_note)
    return {"message": "PDF Uploaded Successfully", "note": new_note}


@app.delete("/api/admin/delete-note/{note_id}")
def delete_old_note(note_id: int, request: Request, admin_email: str = None, db: Session = Depends(get_db)):
    verify_admin(request)
    note = db.query(models.NoteFile).filter(models.NoteFile.id == note_id).first()
    if note:
        if getattr(note, "file_path", None) and "/static/uploads/" in note.file_path:
            safe_remove_file(os.path.join(NOTES_DIR, os.path.basename(note.file_path)))
        db.delete(note)
        db.commit()
        return {"message": "Deleted successfully"}
    return {"error": "Not found"}


@app.get("/api/notes/{subject}")
def get_notes_by_subject(subject: str, db: Session = Depends(get_db)):
    return db.query(models.NoteFile).filter(models.NoteFile.subject == subject).all()


# ==========================================
# 6. Admin Books Upload, Update & Delete (100% Free — Supabase Permanent Storage)
# ==========================================
@app.api_route("/api/books/file/{book_id}", methods=["GET", "HEAD"])
def serve_book_pdf(
    book_id: int,
    request: Request,
    download: int = 0,
    db: Session = Depends(get_db)
):
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    file_key = f"book:{book.id}"
    if request.method == "HEAD":
        if pdf_storage.pdf_exists_in_db(db, file_key):
            return Response(status_code=200, media_type="application/pdf")
        if getattr(book, "file_path", "") and "/static/uploads/books/pdfs/" in book.file_path:
            local_p = os.path.join(BOOKS_PDF_DIR, os.path.basename(book.file_path))
            if os.path.exists(local_p):
                return Response(status_code=200, media_type="application/pdf")
        raise HTTPException(status_code=404, detail="Book PDF not found")

    # 1. Primary: Supabase Private Bucket (auto-migrates legacy DB copies too)
    pdf_bytes = pdf_storage.get_pdf_from_db(db, file_key)
    if pdf_bytes:
        return pdf_storage.build_pdf_response(pdf_bytes, book.title, download=bool(download))

    # 2. Fallback: Older local disk file (if found, auto-rescue to Supabase permanently)
    if getattr(book, "file_path", "") and "/static/uploads/books/pdfs/" in book.file_path:
        local_p = os.path.join(BOOKS_PDF_DIR, os.path.basename(book.file_path))
        if os.path.exists(local_p):
            try:
                with open(local_p, "rb") as f:
                    local_bytes = f.read()
                if local_bytes:
                    try:
                        pdf_storage.save_pdf_to_db(db, file_key, local_bytes)
                        book.file_path = f"{BACKEND_URL.rstrip('/')}/api/books/file/{book.id}"
                        db.commit()
                    except Exception as mig_err:
                        db.rollback()
                        print(f"Book #{book.id} local-to-supabase rescue warning:", mig_err)
                    return pdf_storage.build_pdf_response(local_bytes, book.title, download=bool(download))
            except Exception:
                pass
            disp = "attachment" if download else "inline"
            clean_title = re.sub(r"[^a-zA-Z0-9_\- ]+", "", book.title or "book").strip() or "book"
            return FileResponse(
                path=local_p,
                media_type="application/pdf",
                headers={"Content-Disposition": f'{disp}; filename="{clean_title}.pdf"'}
            )

    raise HTTPException(
        status_code=404,
        detail="Book PDF file not found on server. Please re-upload from Admin Panel."
    )


@app.post("/api/admin/upload-book/")
async def admin_upload_book(
    request: Request,
    title: str = Form(...),
    category: str = Form(...),
    author: Optional[str] = Form(""),
    description: Optional[str] = Form(""),
    price: int = Form(0),
    admin_email: Optional[str] = Form(None),
    thumbnail_url: Optional[str] = Form(None),
    thumbnail: Optional[UploadFile] = File(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    uploaded_file_key: Optional[str] = None
    try:
        pdf_bytes = await pdf_storage.validate_and_read_pdf(file)

        final_thumb_path = ""
        if thumbnail and thumbnail.filename:
            final_thumb_path = await _save_thumbnail_permanent(thumbnail, BOOKS_THUMB_DIR, "books/thumbnails")
        elif thumbnail_url and thumbnail_url.strip():
            final_thumb_path = thumbnail_url.strip()

        new_book = models.BookFile(
            title=title.strip(),
            category=category.strip(),
            author=(author or "").strip(),
            description=(description or "").strip(),
            thumbnail_path=final_thumb_path,
            file_path="pending",
            file_size=pdf_storage.format_size_mb(len(pdf_bytes)),
            price=0  # Books are always 100% Free
        )
        db.add(new_book)
        db.flush()

        uploaded_file_key = f"book:{new_book.id}"
        pdf_storage.save_pdf_to_db(db, uploaded_file_key, pdf_bytes)
        new_book.file_path = f"{BACKEND_URL.rstrip('/')}/api/books/file/{new_book.id}"

        db.commit()
        db.refresh(new_book)
        return {
            "message": "Book Uploaded Successfully",
            "book": new_book,
            "storage": "supabase" if pdf_storage.is_supabase_configured() else "database",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        if uploaded_file_key:
            try:
                pdf_storage.delete_pdf_from_db(db, uploaded_file_key)
            except Exception:
                pass
        return {"error": f"Upload error: {str(e)}"}


@app.get("/api/books/{category}")
def get_books_by_category(category: str, db: Session = Depends(get_db)):
    if category.strip().lower() == "all":
        return db.query(models.BookFile).all()
    return db.query(models.BookFile).filter(models.BookFile.category == category).all()


@app.put("/api/admin/update-book/{book_id}")
async def update_book(
    book_id: int,
    request: Request,
    title: Optional[str] = Form(None),
    category: Optional[str] = Form(None),
    author: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    admin_email: Optional[str] = Form(None),
    thumbnail_url: Optional[str] = Form(None),
    thumbnail: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    verify_admin(request)
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        return {"error": "Book not found"}

    try:
        if title and title.strip():
            book.title = title.strip()
        if category and category.strip():
            book.category = category.strip()
        if author is not None:
            book.author = author.strip()
        if description is not None:
            book.description = description.strip()

        if thumbnail and thumbnail.filename:
            old_thumb = getattr(book, "thumbnail_path", None)
            if old_thumb and "/static/uploads/" in old_thumb:
                safe_remove_file(os.path.join(BOOKS_THUMB_DIR, os.path.basename(old_thumb)))
            book.thumbnail_path = await _save_thumbnail_permanent(thumbnail, BOOKS_THUMB_DIR, "books/thumbnails")
        elif thumbnail_url and thumbnail_url.strip():
            book.thumbnail_path = thumbnail_url.strip()

        if file and file.filename:
            pdf_bytes = await pdf_storage.validate_and_read_pdf(file)
            old_pdf = getattr(book, "file_path", None)
            if old_pdf and "/static/uploads/" in old_pdf:
                safe_remove_file(os.path.join(BOOKS_PDF_DIR, os.path.basename(old_pdf)))

            pdf_storage.save_pdf_to_db(db, f"book:{book.id}", pdf_bytes)
            book.file_path = f"{BACKEND_URL.rstrip('/')}/api/books/file/{book.id}"
            book.file_size = pdf_storage.format_size_mb(len(pdf_bytes))

        db.commit()
        db.refresh(book)
        return {
            "message": "Book Updated Successfully",
            "book": book,
            "storage": "supabase" if pdf_storage.is_supabase_configured() else "database",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Update error: {str(e)}"}


@app.delete("/api/admin/delete-book/{book_id}")
def delete_book(
    book_id: int,
    request: Request,
    admin_email: Optional[str] = None,
    db: Session = Depends(get_db)
):
    verify_admin(request)
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        return {"error": "Not found"}

    try:
        pdf_storage.delete_pdf_from_db(db, f"book:{book.id}")
        if getattr(book, "file_path", None) and "/static/uploads/" in book.file_path:
            safe_remove_file(os.path.join(BOOKS_PDF_DIR, os.path.basename(book.file_path)))
        if getattr(book, "thumbnail_path", None) and "/static/uploads/" in book.thumbnail_path:
            safe_remove_file(os.path.join(BOOKS_THUMB_DIR, os.path.basename(book.thumbnail_path)))
        db.delete(book)
        db.commit()
        return {"message": "Book deleted successfully"}
    except Exception as e:
        db.rollback()
        return {"error": f"Delete error: {str(e)}"}


# ==========================================
# 7. Razorpay Integration (Tamper-Proof Pricing)
# ==========================================
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()


def get_razorpay_client():
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET or "your_key" in RAZORPAY_KEY_ID:
        raise HTTPException(
            status_code=503,
            detail="Payment gateway keys are not configured yet. Please add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in Render Environment."
        )
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def resolve_expected_price(db: Session, item_type: str, item_title: str) -> int:
    if (item_type or "").strip().lower() == "premium":
        return get_active_yearly_price()
    norm_title = (item_title or "").strip().lower()
    if norm_title:
        matched_note = db.query(models.Note).filter(
            func.lower(models.Note.title) == norm_title
        ).first()
        if matched_note:
            note_price = int(getattr(matched_note, "price", 0) or 0)
            if note_price > 0:
                return note_price
    return DEFAULT_HD_NOTE_PRICE


@app.get("/api/pricing/yearly")
@app.get("/api/pricing/current")
def get_yearly_pricing():
    return get_yearly_pricing_state()


class CreateOrderRequest(BaseModel):
    email: Optional[str] = ""
    item_title: str
    item_type: str
    amount: Optional[int] = None  # Ignored — server enforces tamper-proof price


@app.post("/api/payment/create-order")
@app.post("/api/payment/create-order/")
def create_payment_order(data: CreateOrderRequest, db: Session = Depends(get_db)):
    try:
        client = get_razorpay_client()
        expected_rupees = resolve_expected_price(db, data.item_type, data.item_title)
        amount_paise = expected_rupees * 100

        order = client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "payment_capture": 1,
            "notes": {
                "email": (data.email or "").strip().lower(),
                "item_title": data.item_title.strip()[:120],
                "item_type": data.item_type.strip().lower(),
            },
        })
        return {
            "order_id": order["id"],
            "id": order["id"],
            "amount": order["amount"],
            "currency": order.get("currency", "INR"),
            "key_id": RAZORPAY_KEY_ID,
            "key": RAZORPAY_KEY_ID,
            "price_inr": expected_rupees,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Order creation failed: {str(e)}")


class VerifyPaymentRequest(BaseModel):
    email: str
    razorpay_payment_id: str
    razorpay_order_id: str
    razorpay_signature: str
    item_title: str
    item_type: str


@app.post("/api/payment/verify")
@app.post("/api/payment/verify/")
def verify_payment(data: VerifyPaymentRequest, db: Session = Depends(get_db)):
    try:
        client = get_razorpay_client()

        # 1. Cryptographic signature check
        client.utility.verify_payment_signature({
            "razorpay_order_id": data.razorpay_order_id,
            "razorpay_payment_id": data.razorpay_payment_id,
            "razorpay_signature": data.razorpay_signature
        })

        # 2. Server-side amount & owner verification (blocks ₹1 tampering & cross-user replay)
        rzp_order = client.order.fetch(data.razorpay_order_id)
        paid_paise = int(rzp_order.get("amount", 0))
        expected_rupees = resolve_expected_price(db, data.item_type, data.item_title)
        if paid_paise < expected_rupees * 100:
            return {"error": f"Payment amount mismatch! Expected ₹{expected_rupees}."}

        order_notes = rzp_order.get("notes") or {}
        if isinstance(order_notes, dict):
            order_email = (order_notes.get("email") or "").strip().lower()
            if order_email and order_email != data.email.strip().lower():
                return {"error": "Order email mismatch detected."}

        # 3. Unlock in PostgreSQL DB
        user = get_user_by_email(db, data.email)
        if not user:
            return {"error": "User not found"}

        if data.item_type.strip().lower() == "premium":
            expires_at = datetime.utcnow() + timedelta(days=365)
            db.execute(
                text(
                    "UPDATE users SET subscription_plan = 'Yearly Premium Plan', "
                    "is_premium = TRUE, premium_expires_at = :exp WHERE id = :uid"
                ),
                {"uid": user.id, "exp": expires_at}
            )
        else:
            current_items = getattr(user, "purchased_items", []) or []
            norm_title = data.item_title.strip().lower()
            already_unlocked = any(
                isinstance(item, dict)
                and bool(item.get("unlocked"))
                and (item.get("title") or "").strip().lower() == norm_title
                for item in current_items
            )
            if not already_unlocked:
                matched_note = db.query(models.Note).filter(
                    func.lower(models.Note.title) == norm_title
                ).first()
                new_purchase = {
                    "title": data.item_title.strip(),
                    "type": data.item_type,
                    "unlocked": True,
                    "payment_id": data.razorpay_payment_id,
                    "time": datetime.now().strftime("%I:%M %p, %d %b"),
                    "size": getattr(matched_note, "file_size", None) or "HD PDF",
                }
                if matched_note:
                    new_purchase["note_id"] = matched_note.id
                    new_purchase["is_premium"] = bool(getattr(matched_note, "is_premium", True))
                    new_purchase["url"] = f"{BACKEND_URL}/api/branch-notes/download/{matched_note.id}"

                updated_items = [new_purchase] + list(current_items)
                user.purchased_items = updated_items
                flag_modified(user, "purchased_items")

        db.commit()
        log_analytics_event(
            db=db,
            event_type="payment",
            page_path="/payment",
            item_title=data.item_title,
            category=data.item_type,
            amount=expected_rupees,
            user_email=data.email,
        )
        return {"message": "Payment Verified & Content Unlocked!"}

    except razorpay.errors.SignatureVerificationError:
        return {"error": "Fake Payment Detected. Signature Mismatch!"}
    except HTTPException as he:
        return {"error": he.detail}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


# ==========================================
# Multi-Branch Helpers (Degree-Isolated Exact Token Filtering)
# ==========================================
ALL_BRANCH_TOKENS = {"all", "all-branches", "all_branches", "common", "1st-year", "first-year"}
CANONICAL_BRANCH_SLUGS = ["cse", "cse-aiml", "cse-ds", "it", "ece", "me", "ce", "ee"]

POLYTECHNIC_BRANCH_SLUGS = {"poly-cse", "poly-me", "poly-ce", "poly-ee", "poly-ece", "poly-it"}
PHARMACY_BRANCH_SLUGS = {"b-pharm", "d-pharm", "m-pharm", "pharmaceutics", "pharmacology", "pharm-chem"}
MBA_BRANCH_SLUGS = {"mba-core", "mba-marketing", "mba-finance", "mba-hr", "mba-operations", "mba-analytics"}
MTECH_BRANCH_SLUGS = {"mtech-cse", "mtech-ds-ai", "mtech-vlsi", "mtech-me", "mtech-ce", "mtech-ee"}
NURSING_BRANCH_SLUGS = {"bsc-nursing", "gnm-nursing", "anm-nursing", "pb-bsc-nursing", "msc-nursing"}

DEGREE_ALL_TOKEN_MAP = {
    **{s: "poly-all" for s in POLYTECHNIC_BRANCH_SLUGS},
    **{s: "pharmacy-all" for s in PHARMACY_BRANCH_SLUGS},
    **{s: "mba-all" for s in MBA_BRANCH_SLUGS},
    **{s: "mtech-all" for s in MTECH_BRANCH_SLUGS},
    **{s: "nursing-all" for s in NURSING_BRANCH_SLUGS},
}

ALL_KNOWN_ORDERED_SLUGS = (
    CANONICAL_BRANCH_SLUGS
    + sorted(POLYTECHNIC_BRANCH_SLUGS)
    + sorted(PHARMACY_BRANCH_SLUGS)
    + sorted(MBA_BRANCH_SLUGS)
    + sorted(MTECH_BRANCH_SLUGS)
    + sorted(NURSING_BRANCH_SLUGS)
)

SAFE_BRANCH_SLUG_RE = re.compile(r"^[a-z0-9._-]+$")


def normalize_branch_value(
    branch: Optional[str] = None,
    branches: Optional[List[str]] = None,
    uppercase: bool = False,
) -> str:
    """Single branch, CSV, repeated FormData list, ya 'all' ko clean canonical format mein convert karta hai."""
    raw_items: List[str] = []
    if branches:
        raw_items.extend(branches)
    if not raw_items and branch:
        raw_items.append(branch)

    tokens: List[str] = []
    seen = set()
    for item in raw_items:
        if not item:
            continue
        for part in str(item).split(","):
            clean_lower = part.strip().lower()
            if not clean_lower:
                continue
            if clean_lower in ALL_BRANCH_TOKENS:
                return "ALL" if uppercase else "all"
            if not SAFE_BRANCH_SLUG_RE.fullmatch(clean_lower):
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid branch identifier: {clean_lower}",
                )
            if clean_lower not in seen:
                seen.add(clean_lower)
                tokens.append(clean_lower)

    if not tokens:
        raise HTTPException(
            status_code=422,
            detail="Please select at least one branch or 'All Branches'.",
        )

    # Exact equality: sirf tabhi 'all' banega jab exactly 8 B.Tech branches select hon
    if seen == set(CANONICAL_BRANCH_SLUGS):
        return "ALL" if uppercase else "all"

    ordered = [b for b in ALL_KNOWN_ORDERED_SLUGS if b in seen] + [
        b for b in tokens if b not in ALL_KNOWN_ORDERED_SLUGS
    ]
    if uppercase:
        ordered = [b.upper() for b in ordered]
    return ",".join(ordered)


def apply_branch_filter(query, column, target_branch: Optional[str], db: Session):
    """Degree-isolated exact token filter: zero substring leakage, zero cross-degree 'all' leakage, aur strict slug validation."""
    cleaned = (target_branch or "").strip().lower()
    if not cleaned or cleaned in ALL_BRANCH_TOKENS:
        return query

    if not SAFE_BRANCH_SLUG_RE.fullmatch(cleaned):
        return query.filter(literal(False))

    group_all_token = DEGREE_ALL_TOKEN_MAP.get(cleaned, "all")

    try:
        bind = db.get_bind()
        dialect = bind.dialect.name if bind is not None else ""
    except Exception:
        dialect = ""

    clean_csv = func.replace(func.lower(func.coalesce(column, "")), " ", "")

    if dialect == "postgresql":
        branch_arr = func.string_to_array(clean_csv, ",")
        return query.filter(
            or_(
                clean_csv == group_all_token,
                branch_arr.op("&&")(
                    func.string_to_array(f"{cleaned},{group_all_token}", ",")
                ),
            )
        )

    safe_cleaned = cleaned.replace("\\", "\\\\").replace("_", "\\_")
    safe_group_all = group_all_token.replace("\\", "\\\\").replace("_", "\\_")
    padded_col = literal(",") + clean_csv + literal(",")
    return query.filter(
        or_(
            clean_csv == group_all_token,
            padded_col.like(f"%,{safe_cleaned},%", escape="\\"),
            padded_col.like(f"%,{safe_group_all},%", escape="\\"),
        )
    )


# ==========================================
# 8. Freemium Branch Notes API (Secure Download, GET, Upload, UPDATE, DELETE)
# ==========================================
@app.api_route("/api/branch-notes/download/{note_id}", methods=["GET", "HEAD"])
def download_branch_note(
    note_id: int,
    request: Request,
    token: Optional[str] = None,
    download: int = 0,
    db: Session = Depends(get_db)
):
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")

    # Strict 3-layer Premium Lock (NEVER auto-downloads without valid payment/admin token)
    if bool(getattr(note, "is_premium", False)):
        auth_header = request.headers.get("authorization", "")
        raw_token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else (token or "").strip()

        verified_admin = verify_admin_token(raw_token)
        verified_email = verified_admin or verify_auth_token(raw_token)
        if not verified_email:
            raise HTTPException(status_code=401, detail="Login required to download premium notes")

        has_access = bool(verified_admin) or (verified_email == ADMIN_EMAIL)
        if not has_access:
            user = get_user_by_email(db, verified_email)
            if user_has_active_premium(db, user):
                has_access = True
            elif user:
                purchased = getattr(user, "purchased_items", []) or []
                note_title_norm = (note.title or "").strip().lower()
                has_access = any(
                    isinstance(item, dict)
                    and bool(item.get("unlocked"))
                    and (item.get("title") or "").strip().lower() == note_title_norm
                    for item in purchased
                )

        if not has_access:
            raise HTTPException(status_code=403, detail="Please unlock this Premium Note to download")

    file_key = f"note:{note.id}"
    if request.method == "HEAD":
        if pdf_storage.pdf_exists_in_db(db, file_key):
            return Response(status_code=200, media_type="application/pdf")
    else:
        pdf_bytes = pdf_storage.get_pdf_from_db(db, file_key)
        if pdf_bytes:
            return pdf_storage.build_pdf_response(pdf_bytes, note.title, download=bool(download))

    # Fallback to local disk for older files
    pdf_ref = getattr(note, "pdf_link", "") or ""
    if pdf_ref.startswith("private:") and not pdf_ref.startswith("private:db:"):
        safe_fname = os.path.basename(pdf_ref.replace("private:", "", 1))
        file_path = os.path.join(PRIVATE_PREMIUM_DIR, safe_fname)
    elif "/static/uploads/branch_notes/" in pdf_ref:
        safe_fname = os.path.basename(pdf_ref)
        file_path = os.path.join(BRANCH_NOTES_DIR, safe_fname)
    else:
        safe_fname = ""
        file_path = ""

    if not safe_fname or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="PDF file not found on server. Please re-upload from Admin Panel.")

    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/pdf")

    disp = "attachment" if download else "inline"
    clean_title = re.sub(r"[^a-zA-Z0-9_\- ]+", "", note.title or "note").strip() or "note"
    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{clean_title}.pdf"'}
    )


@app.get("/api/branch-notes/{branch}/{type}")
def get_branch_notes(branch: str, type: str, db: Session = Depends(get_db)):
    is_premium = True if type.lower() == "premium" else False
    query = db.query(models.Note).filter(models.Note.is_premium == is_premium)
    query = apply_branch_filter(query, models.Note.branch, branch, db)
    notes = query.order_by(models.Note.id.desc()).all()
    return [serialize_branch_note(n) for n in notes]


@app.post("/api/branch-notes/upload/")
async def upload_branch_note_pdf(
    request: Request,
    title: str = Form(...),
    branch: Optional[str] = Form(None),
    branches: Optional[List[str]] = Form(None),
    note_type: str = Form(...),  # "free" or "premium"
    pages: int = Form(0),
    price: int = Form(0),
    admin_email: Optional[str] = Form(None),
    thumbnail: Optional[UploadFile] = File(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    try:
        normalized_branch = normalize_branch_value(branch=branch, branches=branches, uppercase=False)
        pdf_bytes = await pdf_storage.validate_and_read_pdf(file)
        is_premium = True if note_type.lower() == "premium" else False

        thumb_url = None
        if thumbnail and thumbnail.filename:
            thumb_url = await _save_thumbnail_permanent(thumbnail, BRANCH_NOTES_THUMB_DIR, "branch_notes/thumbnails")

        final_price = (price if price > 0 else DEFAULT_HD_NOTE_PRICE) if is_premium else 0

        note_kwargs = {
            "title": title.strip(),
            "branch": normalized_branch,
            "is_premium": is_premium,
            "pages": pages,
            "file_size": pdf_storage.format_size_mb(len(pdf_bytes)),
            "pdf_link": "pending",
        }
        if hasattr(models.Note, "price"):
            note_kwargs["price"] = final_price
        if hasattr(models.Note, "thumbnail_path"):
            note_kwargs["thumbnail_path"] = thumb_url

        new_note = models.Note(**note_kwargs)
        db.add(new_note)
        db.flush()

        pdf_storage.save_pdf_to_db(db, f"note:{new_note.id}", pdf_bytes)
        new_note.pdf_link = (
            f"private:db:note:{new_note.id}"
            if is_premium
            else f"{BACKEND_URL}/api/branch-notes/download/{new_note.id}"
        )

        db.commit()
        db.refresh(new_note)
        return serialize_branch_note(new_note)
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Upload error: {str(e)}"}


@app.put("/api/branch-notes/{note_id}")
async def update_branch_note(
    note_id: int,
    request: Request,
    title: Optional[str] = Form(None),
    branch: Optional[str] = Form(None),
    branches: Optional[List[str]] = Form(None),
    pages: Optional[str] = Form(None),
    price: Optional[str] = Form(None),
    admin_email: Optional[str] = Form(None),
    thumbnail_url: Optional[str] = Form(None),
    thumbnail: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        return {"error": "Note not found"}

    try:
        if title and title.strip():
            note.title = title.strip()

        if (branch and branch.strip()) or branches:
            note.branch = normalize_branch_value(branch=branch, branches=branches, uppercase=False)

        if pages is not None and str(pages).strip().isdigit():
            note.pages = int(str(pages).strip())

        if price is not None and str(price).strip().isdigit() and hasattr(models.Note, "price"):
            note.price = int(str(price).strip()) if bool(getattr(note, "is_premium", False)) else 0

        if thumbnail and thumbnail.filename:
            old_thumb = getattr(note, "thumbnail_path", None)
            if old_thumb and "/static/uploads/" in old_thumb:
                safe_remove_file(os.path.join(BRANCH_NOTES_THUMB_DIR, os.path.basename(old_thumb)))
            if hasattr(models.Note, "thumbnail_path"):
                note.thumbnail_path = await _save_thumbnail_permanent(
                    thumbnail, BRANCH_NOTES_THUMB_DIR, "branch_notes/thumbnails"
                )
        elif thumbnail_url and thumbnail_url.strip():
            if hasattr(models.Note, "thumbnail_path"):
                note.thumbnail_path = thumbnail_url.strip()

        if file and file.filename:
            pdf_bytes = await pdf_storage.validate_and_read_pdf(file)
            is_premium = bool(getattr(note, "is_premium", False))

            old_pdf = getattr(note, "pdf_link", "") or ""
            if old_pdf.startswith("private:") and not old_pdf.startswith("private:db:"):
                safe_remove_file(os.path.join(PRIVATE_PREMIUM_DIR, os.path.basename(old_pdf.replace("private:", "", 1))))
            elif old_pdf and "/static/uploads/" in old_pdf:
                safe_remove_file(os.path.join(BRANCH_NOTES_DIR, os.path.basename(old_pdf)))

            pdf_storage.save_pdf_to_db(db, f"note:{note.id}", pdf_bytes)
            note.pdf_link = (
                f"private:db:note:{note.id}"
                if is_premium
                else f"{BACKEND_URL}/api/branch-notes/download/{note.id}"
            )
            note.file_size = pdf_storage.format_size_mb(len(pdf_bytes))

        db.commit()
        db.refresh(note)
        return {"message": "Note Updated Successfully", "note": serialize_branch_note(note)}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Update error: {str(e)}"}


@app.delete("/api/branch-notes/{note_id}")
def delete_branch_note(note_id: int, request: Request, admin_email: str = None, db: Session = Depends(get_db)):
    verify_admin(request)
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if note:
        pdf_storage.delete_pdf_from_db(db, f"note:{note.id}")
        pdf_ref = getattr(note, "pdf_link", "") or ""
        if pdf_ref.startswith("private:") and not pdf_ref.startswith("private:db:"):
            safe_remove_file(os.path.join(PRIVATE_PREMIUM_DIR, os.path.basename(pdf_ref.replace("private:", "", 1))))
        elif pdf_ref and "/static/uploads/" in pdf_ref:
            safe_remove_file(os.path.join(BRANCH_NOTES_DIR, os.path.basename(pdf_ref)))
        old_thumb = getattr(note, "thumbnail_path", None)
        if old_thumb and "/static/uploads/" in old_thumb:
            safe_remove_file(os.path.join(BRANCH_NOTES_THUMB_DIR, os.path.basename(old_thumb)))
        db.delete(note)
        db.commit()
        return {"message": "Note deleted successfully!"}
    return {"error": "Note not found"}


# ==========================================
# 9. Free PYQ Papers API (Admin + Verified PYQ-Only Members — 100% Secured)
# ==========================================
@app.api_route("/api/pyqs/file/{pyq_id}", methods=["GET", "HEAD"])
def serve_pyq_pdf(
    pyq_id: int,
    request: Request,
    download: int = 0,
    db: Session = Depends(get_db)
):
    pyq = db.query(PyqFile).filter(PyqFile.id == pyq_id).first()
    if not pyq:
        raise HTTPException(status_code=404, detail="PYQ not found")

    file_key = f"pyq:{pyq.id}"
    if request.method == "HEAD":
        if pdf_storage.pdf_exists_in_db(db, file_key):
            return Response(status_code=200, media_type="application/pdf")
        if getattr(pyq, "file_path", "") and "/static/uploads/pyqs/" in pyq.file_path:
            local_p = os.path.join(PYQ_DIR, os.path.basename(pyq.file_path))
            if os.path.exists(local_p):
                return Response(status_code=200, media_type="application/pdf")
        raise HTTPException(status_code=404, detail="PYQ PDF not found")

    pdf_bytes = pdf_storage.get_pdf_from_db(db, file_key)
    if pdf_bytes:
        return pdf_storage.build_pdf_response(pdf_bytes, pyq.title, download=bool(download))

    if getattr(pyq, "file_path", "") and "/static/uploads/pyqs/" in pyq.file_path:
        local_p = os.path.join(PYQ_DIR, os.path.basename(pyq.file_path))
        if os.path.exists(local_p):
            disp = "attachment" if download else "inline"
            clean_title = re.sub(r"[^a-zA-Z0-9_\- ]+", "", pyq.title or "pyq").strip() or "pyq"
            return FileResponse(
                path=local_p,
                media_type="application/pdf",
                headers={"Content-Disposition": f'{disp}; filename="{clean_title}.pdf"'}
            )

    raise HTTPException(status_code=404, detail="PYQ PDF file not found on server. Please re-upload from Admin Panel.")


@app.get("/api/pyqs/")
def get_pyqs(
    state_code: Optional[str] = None,
    college_id: Optional[str] = None,
    branch: Optional[str] = None,
    semester: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(PyqFile)
    if state_code and state_code.strip():
        query = query.filter(func.lower(PyqFile.state_code) == state_code.strip().lower())
    if college_id and college_id.strip():
        query = query.filter(func.lower(PyqFile.college_id) == college_id.strip().lower())
    if branch and branch.strip() and branch.strip().lower() != "all":
        query = apply_branch_filter(query, PyqFile.branch, branch, db)
    if semester and semester.strip() and semester.strip().lower() not in ("all", "all sem"):
        query = query.filter(func.lower(PyqFile.semester) == semester.strip().lower())

    items = query.order_by(PyqFile.id.desc()).all()
    # Public endpoint: never expose staff/admin login emails
    return [serialize_pyq(p, include_uploader=False) for p in items]


@app.get("/api/admin/pyqs/all")
def get_all_pyqs_staff(request: Request, db: Session = Depends(get_db)):
    verify_pyq_staff(request, db)
    items = db.query(PyqFile).order_by(PyqFile.id.desc()).all()
    return [serialize_pyq(p, include_uploader=True) for p in items]


@app.post("/api/admin/pyqs/upload/")
async def admin_upload_pyq(
    request: Request,
    title: str = Form(...),
    state_code: str = Form(...),
    college_id: str = Form(...),
    branch: Optional[str] = Form(None),
    branches: Optional[List[str]] = Form(None),
    semester: str = Form(...),
    exam_year: Optional[str] = Form(""),
    subject_code: Optional[str] = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    staff = verify_pyq_staff(request, db)
    try:
        normalized_branch = normalize_branch_value(branch=branch, branches=branches, uppercase=True)
        pdf_bytes = await pdf_storage.validate_and_read_pdf(file)

        new_pyq = PyqFile(
            title=title.strip(),
            state_code=state_code.strip().upper(),
            college_id=college_id.strip().lower(),
            branch=normalized_branch,
            semester=semester.strip(),
            exam_year=(exam_year or "").strip(),
            subject_code=(subject_code or "").strip().upper(),
            file_path="pending",
            file_size=pdf_storage.format_size_mb(len(pdf_bytes)),
            uploaded_by=staff["email"],
        )
        db.add(new_pyq)
        db.flush()

        pdf_storage.save_pdf_to_db(db, f"pyq:{new_pyq.id}", pdf_bytes)
        new_pyq.file_path = f"{BACKEND_URL}/api/pyqs/file/{new_pyq.id}"

        db.commit()
        db.refresh(new_pyq)
        return {"message": "PYQ Uploaded Successfully", "pyq": serialize_pyq(new_pyq, include_uploader=True)}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Upload error: {str(e)}"}


@app.put("/api/admin/pyqs/{pyq_id}")
async def admin_update_pyq(
    pyq_id: int,
    request: Request,
    title: Optional[str] = Form(None),
    branch: Optional[str] = Form(None),
    branches: Optional[List[str]] = Form(None),
    semester: Optional[str] = Form(None),
    exam_year: Optional[str] = Form(None),
    subject_code: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    staff = verify_pyq_staff(request, db)
    pyq = db.query(PyqFile).filter(PyqFile.id == pyq_id).first()
    if not pyq:
        return {"error": "PYQ not found"}

    if staff["role"] != "admin" and (getattr(pyq, "uploaded_by", "") or "").strip().lower() != staff["email"].strip().lower():
        raise HTTPException(status_code=403, detail="Aap sirf apne upload kiye hue PYQ edit kar sakte hain.")

    try:
        if title and title.strip():
            pyq.title = title.strip()
        if (branch and branch.strip()) or branches:
            pyq.branch = normalize_branch_value(branch=branch, branches=branches, uppercase=True)
        if semester and semester.strip():
            pyq.semester = semester.strip()
        if exam_year is not None:
            pyq.exam_year = exam_year.strip()
        if subject_code is not None:
            pyq.subject_code = subject_code.strip().upper()

        if file and file.filename:
            pdf_bytes = await pdf_storage.validate_and_read_pdf(file)
            old_pdf = getattr(pyq, "file_path", None)
            if old_pdf and "/static/uploads/pyqs/" in old_pdf:
                safe_remove_file(os.path.join(PYQ_DIR, os.path.basename(old_pdf)))

            pdf_storage.save_pdf_to_db(db, f"pyq:{pyq.id}", pdf_bytes)
            pyq.file_path = f"{BACKEND_URL}/api/pyqs/file/{pyq.id}"
            pyq.file_size = pdf_storage.format_size_mb(len(pdf_bytes))

        db.commit()
        db.refresh(pyq)
        return {"message": "PYQ Updated Successfully", "pyq": serialize_pyq(pyq, include_uploader=True)}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Update error: {str(e)}"}


@app.delete("/api/admin/pyqs/{pyq_id}")
def admin_delete_pyq(pyq_id: int, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    pyq = db.query(PyqFile).filter(PyqFile.id == pyq_id).first()
    if pyq:
        pdf_storage.delete_pdf_from_db(db, f"pyq:{pyq.id}")
        if getattr(pyq, "file_path", None) and "/static/uploads/pyqs/" in pyq.file_path:
            safe_remove_file(os.path.join(PYQ_DIR, os.path.basename(pyq.file_path)))
        db.delete(pyq)
        db.commit()
        return {"message": "PYQ deleted successfully"}
    return {"error": "PYQ not found"}


# ==========================================
# 10. Dedicated Admin Auth, Team Members & Console APIs
# ==========================================
class AdminLoginRequest(BaseModel):
    email: str
    password: str


class AdminTogglePremiumRequest(BaseModel):
    email: str
    make_premium: bool


class AddMemberRequest(BaseModel):
    name: str
    email: str
    password: str


@app.post("/api/admin/login")
def admin_password_login(data: AdminLoginRequest, request: Request, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    check_admin_rate_limit(client_ip)

    email_clean = data.email.strip().lower()
    pass_clean = data.password.strip()

    # 1. Main Admin Login
    admin_pass = os.getenv("ADMIN_PASSWORD", "").strip()
    if admin_pass and hmac.compare_digest(email_clean, ADMIN_EMAIL) and hmac.compare_digest(pass_clean, admin_pass):
        clear_admin_login_attempts(client_ip)
        token = create_admin_token(ADMIN_EMAIL)
        return {"authenticated": True, "email": ADMIN_EMAIL, "role": "admin", "name": "Admin", "token": token}

    # 2. PYQ Team Member Login
    member = db.query(TeamMember).filter(func.lower(TeamMember.email) == email_clean).first()
    if member and verify_member_password(pass_clean, member.password_hash):
        if not member.is_active:
            raise HTTPException(status_code=403, detail="Aapka account Admin ne block/disable kar diya hai.")
        clear_admin_login_attempts(client_ip)
        member.last_login_at = datetime.utcnow()
        db.commit()
        token = create_member_token(member.email, role=member.role)
        return {
            "authenticated": True,
            "email": member.email,
            "role": member.role,
            "name": member.name,
            "token": token,
        }

    record_failed_admin_login(client_ip)
    raise HTTPException(status_code=401, detail="Galat Email ya Password!")


@app.get("/api/admin/me")
def get_admin_session(request: Request, db: Session = Depends(get_db)):
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    staff = decode_staff_token(token)
    if not staff:
        return {"authenticated": False, "email": None, "role": None}
    if staff["role"] == "admin":
        return {"authenticated": True, "email": staff["email"], "role": "admin", "name": "Admin"}

    member = db.query(TeamMember).filter(
        func.lower(TeamMember.email) == staff["email"],
        TeamMember.is_active == True,
    ).first()
    if not member:
        return {"authenticated": False, "email": None, "role": None}
    return {"authenticated": True, "email": member.email, "role": member.role, "name": member.name}


@app.get("/api/admin/members")
def list_team_members(request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    members = db.query(TeamMember).order_by(TeamMember.id.desc()).all()
    pyq_counts = {
        (email_key or "").lower(): count
        for email_key, count in db.query(func.lower(PyqFile.uploaded_by), func.count(PyqFile.id))
        .group_by(func.lower(PyqFile.uploaded_by))
        .all()
        if email_key
    }
    return [
        {
            "id": m.id,
            "name": m.name,
            "email": m.email,
            "role": m.role,
            "is_active": bool(m.is_active),
            "pyq_count": pyq_counts.get(m.email.lower(), 0),
            "created_at": m.created_at.strftime("%d %b %Y") if m.created_at else "",
        }
        for m in members
    ]


@app.post("/api/admin/members")
def add_team_member(data: AddMemberRequest, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    name_clean = data.name.strip()[:80]
    email_clean = data.email.strip().lower()
    pass_clean = data.password.strip()

    if not name_clean or "@" not in email_clean or "." not in email_clean.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Valid Name aur Email address dalein.")
    if len(pass_clean) < 6 or len(pass_clean) > 128:
        raise HTTPException(status_code=400, detail="Password 6 se 128 characters ke beech hona chahiye.")
    if email_clean == ADMIN_EMAIL:
        raise HTTPException(status_code=400, detail="Main Admin email ko member nahi bana sakte.")

    existing = db.query(TeamMember).filter(func.lower(TeamMember.email) == email_clean).first()
    if existing:
        raise HTTPException(status_code=400, detail="Ye email pehle se member list mein hai.")

    member = TeamMember(
        name=name_clean,
        email=email_clean,
        password_hash=hash_member_password(pass_clean),
        role="pyq_uploader",
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return {"message": f"{member.name} added as PYQ Uploader!", "id": member.id}


@app.post("/api/admin/members/{member_id}/toggle")
def toggle_team_member(member_id: int, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    member = db.query(TeamMember).filter(TeamMember.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    member.is_active = not bool(member.is_active)
    db.commit()
    return {"message": "Member status updated", "is_active": member.is_active}


@app.delete("/api/admin/members/{member_id}")
def delete_team_member(member_id: int, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    member = db.query(TeamMember).filter(TeamMember.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    db.delete(member)
    db.commit()
    return {"message": "Member removed permanently"}


class CreateInviteRequest(BaseModel):
    label: Optional[str] = ""
    email: Optional[str] = ""
    expires_hours: int = 48


class AcceptInviteRequest(BaseModel):
    token: str
    name: str
    email: str
    password: str


def _hash_invite_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


@app.post("/api/admin/invites")
def create_team_invite(data: CreateInviteRequest, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    label_clean = (data.label or "").strip()[:80]
    email_clean = (data.email or "").strip().lower()
    hours = max(1, min(int(data.expires_hours or 48), 168))

    if email_clean:
        if "@" not in email_clean or "." not in email_clean.split("@")[-1]:
            raise HTTPException(status_code=400, detail="Valid email address dalein ya field khali chhod dein.")
        if email_clean == ADMIN_EMAIL:
            raise HTTPException(status_code=400, detail="Main Admin email ko invite nahi kar sakte.")
        existing_member = db.query(TeamMember).filter(func.lower(TeamMember.email) == email_clean).first()
        if existing_member:
            raise HTTPException(status_code=400, detail="Ye email pehle se Team Member hai.")

    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.utcnow() + timedelta(hours=hours)

    invite = TeamInvite(
        token_hash=_hash_invite_token(raw_token),
        label=label_clean or email_clean or "PYQ Uploader Invite",
        invited_email=email_clean,
        role="pyq_uploader",
        is_used=False,
        is_revoked=False,
        expires_at=expires_at,
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)

    invite_url = f"{FRONTEND_URL}/{ADMIN_SECRET_PATH}/invite?token={raw_token}"
    ist_exp = (expires_at + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p")
    return {
        "id": invite.id,
        "invite_url": invite_url,
        "label": invite.label,
        "invited_email": invite.invited_email,
        "expires_at": ist_exp,
    }


@app.get("/api/admin/invites")
def list_team_invites(request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    now_utc = datetime.utcnow()
    invites = db.query(TeamInvite).order_by(TeamInvite.id.desc()).limit(30).all()
    out = []
    for inv in invites:
        if inv.is_used:
            status = "used"
        elif inv.is_revoked:
            status = "revoked"
        elif inv.expires_at and inv.expires_at < now_utc:
            status = "expired"
        else:
            status = "pending"
        out.append({
            "id": inv.id,
            "label": inv.label or "PYQ Invite",
            "invited_email": inv.invited_email or "",
            "used_by_email": inv.used_by_email or "",
            "status": status,
            "created_at": (
                (inv.created_at + timedelta(hours=5, minutes=30)).strftime("%d %b, %I:%M %p")
                if inv.created_at
                else ""
            ),
            "expires_at": (
                (inv.expires_at + timedelta(hours=5, minutes=30)).strftime("%d %b, %I:%M %p")
                if inv.expires_at
                else ""
            ),
        })
    return out


@app.delete("/api/admin/invites/{invite_id}")
def revoke_team_invite(invite_id: int, request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    inv = db.query(TeamInvite).filter(TeamInvite.id == invite_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invite not found")
    db.delete(inv)
    db.commit()
    return {"message": "Invite link revoked"}


@app.get("/api/admin/invite/verify")
def verify_team_invite(token: str, db: Session = Depends(get_db)):
    if not token or len(token.strip()) < 16:
        return {"valid": False, "detail": "Invalid invite link."}
    inv = db.query(TeamInvite).filter(TeamInvite.token_hash == _hash_invite_token(token)).first()
    if not inv or inv.is_revoked:
        return {"valid": False, "detail": "Ye invite link invalid hai ya Admin ne cancel kar diya hai."}
    if inv.is_used:
        return {"valid": False, "detail": "Ye invite link pehle hi use ho chuka hai."}
    if inv.expires_at and inv.expires_at < datetime.utcnow():
        return {"valid": False, "detail": "Ye invite link expire ho chuka hai. Admin se naya link maangein."}
    return {
        "valid": True,
        "label": inv.label or "",
        "invited_email": inv.invited_email or "",
        "role": inv.role,
        "expires_at": (inv.expires_at + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p"),
    }


@app.post("/api/admin/invite/accept")
def accept_team_invite(data: AcceptInviteRequest, request: Request, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    check_admin_rate_limit(client_ip)

    raw_token = (data.token or "").strip()
    if len(raw_token) < 16:
        record_failed_admin_login(client_ip)
        raise HTTPException(status_code=400, detail="Invalid invite link.")

    inv = db.query(TeamInvite).filter(TeamInvite.token_hash == _hash_invite_token(raw_token)).first()
    if not inv or inv.is_revoked:
        record_failed_admin_login(client_ip)
        raise HTTPException(status_code=400, detail="Ye invite link invalid ya cancel ho chuka hai.")
    if inv.is_used:
        raise HTTPException(status_code=400, detail="Ye invite link pehle hi use ho chuka hai.")
    if inv.expires_at and inv.expires_at < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Ye invite link expire ho chuka hai.")

    name_clean = (data.name or "").strip()[:80]
    email_clean = (data.email or "").strip().lower()
    pass_clean = (data.password or "").strip()

    if len(name_clean) < 2:
        raise HTTPException(status_code=400, detail="Apna poora naam dalein.")
    if "@" not in email_clean or "." not in email_clean.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Valid Gmail / Email address dalein.")
    if email_clean == ADMIN_EMAIL:
        raise HTTPException(status_code=400, detail="Ye email allowed nahi hai.")
    if inv.invited_email and email_clean != inv.invited_email.strip().lower():
        raise HTTPException(
            status_code=400,
            detail=f"Ye invite sirf {inv.invited_email} ke liye valid hai.",
        )
    if len(pass_clean) < 6 or len(pass_clean) > 128:
        raise HTTPException(status_code=400, detail="Password kam se kam 6 characters ka hona chahiye.")

    existing = db.query(TeamMember).filter(func.lower(TeamMember.email) == email_clean).first()
    if existing:
        raise HTTPException(status_code=400, detail="Ye email pehle se registered hai. Seedha /admin par login karein.")

    now_utc = datetime.utcnow()
    member = TeamMember(
        name=name_clean,
        email=email_clean,
        password_hash=hash_member_password(pass_clean),
        role="pyq_uploader",
        is_active=True,
        last_login_at=now_utc,
    )
    inv.is_used = True
    inv.used_by_email = email_clean

    db.add(member)
    db.commit()
    db.refresh(member)
    clear_admin_login_attempts(client_ip)

    token = create_member_token(member.email, role=member.role)
    return {
        "authenticated": True,
        "email": member.email,
        "role": member.role,
        "name": member.name,
        "token": token,
        "message": "Account activated! Redirecting to PYQ Uploader Console...",
    }


@app.get("/api/admin/overview")
def get_admin_overview(request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    try:
        users = db.query(models.User).all()
        total_users = len(users)
        premium_users = sum(1 for u in users if user_has_active_premium(db, u))
        total_downloads = sum((getattr(u, "downloads_count", 0) or 0) for u in users)

        single_note_unlocks = 0
        for u in users:
            items = getattr(u, "purchased_items", []) or []
            single_note_unlocks += sum(
                1 for item in items if isinstance(item, dict) and bool(item.get("unlocked"))
            )

        total_books = db.query(models.BookFile).count()
        all_notes = db.query(models.Note).all()
        free_notes = sum(1 for n in all_notes if not bool(getattr(n, "is_premium", False)))
        premium_notes = sum(1 for n in all_notes if bool(getattr(n, "is_premium", False)))
        total_pyqs = db.query(PyqFile).count()

        return {
            "total_users": total_users,
            "premium_users": premium_users,
            "total_downloads": total_downloads,
            "single_note_unlocks": single_note_unlocks,
            "total_books": total_books,
            "total_notes": len(all_notes),
            "free_notes": free_notes,
            "premium_notes": premium_notes,
            "total_pyqs": total_pyqs,
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/admin/branch-notes/all")
def get_all_branch_notes_admin(request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    notes = db.query(models.Note).order_by(models.Note.id.desc()).all()
    return [serialize_branch_note(n) for n in notes]


@app.get("/api/admin/users")
def get_all_users_admin(request: Request, db: Session = Depends(get_db)):
    verify_admin(request)
    users = db.query(models.User).order_by(models.User.id.desc()).all()
    result = []
    for u in users:
        active_prem = user_has_active_premium(db, u)
        expires_at = get_user_premium_expiry(db, u.id)
        downloads = getattr(u, "downloads_count", 0) or 0
        items = getattr(u, "purchased_items", []) or []
        unlocked_titles = [
            item.get("title")
            for item in items
            if isinstance(item, dict) and bool(item.get("unlocked")) and item.get("title")
        ]
        result.append({
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "is_premium": active_prem,
            "plan": (getattr(u, "subscription_plan", None) or "Free User") if active_prem else "Free User",
            "validity": (
                f"Till {expires_at.strftime('%d %b %Y')}" if (active_prem and expires_at) else ("1 Year Access" if active_prem else "-")
            ),
            "downloads": downloads,
            "points": downloads * 10,
            "unlocked_notes": unlocked_titles,
        })
    return result


@app.post("/api/admin/users/toggle-premium")
def admin_toggle_user_premium(
    data: AdminTogglePremiumRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    verify_admin(request)
    user = get_user_by_email(db, data.email)
    if not user:
        return {"error": "User not found"}

    try:
        if data.make_premium:
            expires_at = datetime.utcnow() + timedelta(days=365)
            db.execute(
                text(
                    "UPDATE users SET subscription_plan = 'Yearly Premium Plan', "
                    "is_premium = TRUE, premium_expires_at = :exp WHERE id = :uid"
                ),
                {"uid": user.id, "exp": expires_at}
            )
            msg = f"Yearly Premium activated for {user.email}"
        else:
            db.execute(
                text(
                    "UPDATE users SET subscription_plan = 'Free User', "
                    "is_premium = FALSE, premium_expires_at = NULL WHERE id = :uid"
                ),
                {"uid": user.id}
            )
            msg = f"Premium revoked for {user.email}"

        db.commit()
        return {"message": msg, "is_premium": data.make_premium}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


# ==========================================
# 11. Live Analytics Tracking & Graph APIs (Zero Fake Data, IST Timezone)
# ==========================================
IST_OFFSET = timedelta(hours=5, minutes=30)
ALLOWED_ANALYTICS_DAYS = {1, 7, 30, 60, 90}


class AnalyticsEvent(models.Base):
    __tablename__ = "analytics_events"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String, index=True, nullable=False)  # visit, click, download, payment
    page_path = Column(String, default="/")
    item_title = Column(String, default="")
    category = Column(String, default="")
    amount = Column(Integer, default=0)
    user_email = Column(String, default="")
    device_type = Column(String, default="Desktop")
    browser = Column(String, default="Other")
    ip_hash = Column(String, default="")
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


try:
    AnalyticsEvent.__table__.create(bind=engine, checkfirst=True)
except Exception as e:
    print("Analytics Table Sync Warning:", e)


def _clean_analytics_text(val: Optional[str], max_len: int) -> str:
    if not val:
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(val)).strip()
    return cleaned[:max_len]


def _parse_user_agent(ua: str):
    u = (ua or "").lower()
    device = "Mobile" if any(k in u for k in ["mobile", "android", "iphone", "ipad"]) else "Desktop"
    if "edg" in u:
        browser = "Edge"
    elif "opr" in u or "opera" in u:
        browser = "Opera"
    elif "chrome" in u or "crios" in u:
        browser = "Chrome"
    elif "firefox" in u or "fxios" in u:
        browser = "Firefox"
    elif "safari" in u:
        browser = "Safari"
    else:
        browser = "Other"
    return device, browser


def _hash_ip(ip: str) -> str:
    if not ip:
        return ""
    return hashlib.sha256(f"{AUTH_SECRET}:{ip}".encode()).hexdigest()[:16]


def log_analytics_event(
    db: Session,
    event_type: str,
    page_path: str = "/",
    item_title: str = "",
    category: str = "",
    amount: int = 0,
    user_email: str = "",
    request: Optional[Request] = None,
):
    try:
        ua = request.headers.get("user-agent", "") if request else ""
        device, browser = _parse_user_agent(ua) if request else ("Server", "System")
        ip_h = _hash_ip(get_client_ip(request)) if request else ""
        ev = AnalyticsEvent(
            event_type=_clean_analytics_text(event_type, 30).lower(),
            page_path=_clean_analytics_text(page_path or "/", 180) or "/",
            item_title=_clean_analytics_text(item_title, 180),
            category=_clean_analytics_text(category, 60),
            amount=max(0, int(amount or 0)),
            user_email=_clean_analytics_text(user_email, 120).lower(),
            device_type=device,
            browser=browser,
            ip_hash=ip_h,
            created_at=datetime.utcnow(),
        )
        db.add(ev)
        db.commit()
    except Exception:
        db.rollback()


class TrackEventRequest(BaseModel):
    event_type: str  # only "visit" or "click" allowed from public frontend
    page_path: Optional[str] = "/"
    item_title: Optional[str] = ""
    category: Optional[str] = ""
    user_email: Optional[str] = ""


@app.post("/api/analytics/track")
def track_public_analytics(
    data: TrackEventRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    ev_type = (data.event_type or "").strip().lower()
    if ev_type not in ("visit", "click"):
        return {"ok": False, "detail": "Ignored"}

    path = _clean_analytics_text(data.page_path or "/", 180) or "/"
    path_lower = path.lower()
    secret_prefix = f"/{ADMIN_SECRET_PATH.strip('/').lower()}" if ADMIN_SECRET_PATH else ""

    if (
        path_lower.startswith("/admin")
        or path_lower.startswith("/topics/studio")
        or (secret_prefix and path_lower.startswith(secret_prefix))
    ):
        return {"ok": True, "ignored": "admin_path"}

    log_analytics_event(
        db=db,
        event_type=ev_type,
        page_path=path,
        item_title=data.item_title or "",
        category=data.category or "",
        user_email=data.user_email or "",
        request=request,
    )
    return {"ok": True}

@app.get("/api/admin/analytics")
def get_admin_analytics(
    request: Request,
    response: Response,
    days: int = 7,
    limit: int = 30,
    log_period: str = "recent",
    log_date: Optional[str] = None,
    log_offset: int = 0,
    db: Session = Depends(get_db)
):
    verify_admin(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"

    # Strictly clamp/snap allowed chart windows (1d Live, 7d, 1M=30d, 2M=60d, 3M=90d, 1Y=365d)
    if days >= 365:
        days = 365
    elif days >= 90:
        days = 90
    elif days >= 60:
        days = 60
    elif days >= 30:
        days = 30
    elif days == 1:
        days = 1
    else:
        days = 7

    safe_limit = min(max(int(limit or 30), 1), 200)
    safe_offset = max(int(log_offset or 0), 0)

    clean_period = (log_period or "recent").strip().lower()
    if clean_period not in {"recent", "day", "month", "year"}:
        clean_period = "recent"

    now_utc = datetime.utcnow()
    now_ist = now_utc + IST_OFFSET
    today_date = now_ist.date()
    start_date = today_date - timedelta(days=days - 1)
    start_utc = datetime.combine(start_date, datetime.min.time()) - IST_OFFSET
    live_cutoff_utc = now_utc - timedelta(minutes=5)

    # Lightweight column query for fast chart & KPI aggregation
    events = (
        db.query(
            AnalyticsEvent.id,
            AnalyticsEvent.event_type,
            AnalyticsEvent.page_path,
            AnalyticsEvent.item_title,
            AnalyticsEvent.amount,
            AnalyticsEvent.user_email,
            AnalyticsEvent.device_type,
            AnalyticsEvent.browser,
            AnalyticsEvent.ip_hash,
            AnalyticsEvent.created_at,
        )
        .filter(AnalyticsEvent.created_at >= start_utc)
        .order_by(AnalyticsEvent.created_at.desc())
        .all()
    )

    # Pre-fill EVERY date & month with strictly 0 (Zero fake data)
    daily_map = {}
    ordered_dates = []
    monthly_map = {}
    ordered_months = []

    for i in range(days):
        d = start_date + timedelta(days=i)
        key = d.isoformat()
        ordered_dates.append(key)
        daily_map[key] = {
            "date": key,
            "label": d.strftime("%d %b"),
            "visits": 0,
            "clicks": 0,
            "downloads": 0,
            "revenue": 0,
        }
        m_key = d.strftime("%Y-%m")
        if m_key not in monthly_map:
            ordered_months.append(m_key)
            monthly_map[m_key] = {
                "month": m_key,
                "label": d.strftime("%b %Y"),
                "visits": 0,
                "clicks": 0,
                "downloads": 0,
                "revenue": 0,
            }

    section_counts = {"Home": 0, "Notes": 0, "Books": 0, "PYQ": 0, "Topics": 0, "Other": 0}
    device_counts = {"Mobile": 0, "Desktop": 0}
    browser_counts = {"Chrome": 0, "Safari": 0, "Edge": 0, "Firefox": 0, "Other": 0}
    item_stats = {}
    unique_ips = set()
    active_now_keys = set()

    total_visits = 0
    total_clicks = 0
    total_downloads = 0
    real_revenue = 0
    real_orders = 0

    for ev in events:
        ev_utc = ev.created_at or now_utc
        ist_dt = ev_utc + IST_OFFSET
        day_key = ist_dt.date().isoformat()
        month_key = ist_dt.strftime("%Y-%m")
        bucket = daily_map.get(day_key)
        m_bucket = monthly_map.get(month_key)

        if ev_utc >= live_cutoff_utc:
            active_id = ev.ip_hash or ev.user_email
            if active_id:
                active_now_keys.add(active_id)

        if ev.event_type == "visit":
            total_visits += 1
            if bucket:
                bucket["visits"] += 1
            if m_bucket:
                m_bucket["visits"] += 1
            if ev.ip_hash:
                unique_ips.add(ev.ip_hash)

            p = (ev.page_path or "/").lower()
            if p == "/" or p.startswith("/?"):
                section_counts["Home"] += 1
            elif "/notes" in p:
                section_counts["Notes"] += 1
            elif "/pyq" in p:
                section_counts["PYQ"] += 1
            elif "/book" in p:
                section_counts["Books"] += 1
            elif "/topics" in p:
                section_counts["Topics"] += 1
            else:
                section_counts["Other"] += 1

            if ev.device_type in device_counts:
                device_counts[ev.device_type] += 1
            b_key = ev.browser if ev.browser in browser_counts else "Other"
            browser_counts[b_key] += 1

        elif ev.event_type == "click":
            total_clicks += 1
            if bucket:
                bucket["clicks"] += 1
            if m_bucket:
                m_bucket["clicks"] += 1
            title = (ev.item_title or "").strip()
            if title:
                st = item_stats.setdefault(title, {"title": title, "clicks": 0, "downloads": 0})
                st["clicks"] += 1

        elif ev.event_type == "download":
            total_downloads += 1
            if bucket:
                bucket["downloads"] += 1
            if m_bucket:
                m_bucket["downloads"] += 1
            title = (ev.item_title or "").strip()
            if title:
                st = item_stats.setdefault(title, {"title": title, "clicks": 0, "downloads": 0})
                st["downloads"] += 1

        elif ev.event_type == "payment":
            real_orders += 1
            amt = int(ev.amount or 0)
            real_revenue += amt
            if bucket:
                bucket["revenue"] += amt
            if m_bucket:
                m_bucket["revenue"] += amt

    today_bucket = daily_map.get(
        today_date.isoformat(),
        {"visits": 0, "clicks": 0, "downloads": 0, "revenue": 0},
    )

    top_items = sorted(
        item_stats.values(),
        key=lambda x: (x["downloads"], x["clicks"]),
        reverse=True,
    )[:8]

    # Dedicated Activity Stream Query: Recent / Day / Month / Year + Pagination
    log_q = db.query(
        AnalyticsEvent.id,
        AnalyticsEvent.event_type,
        AnalyticsEvent.page_path,
        AnalyticsEvent.item_title,
        AnalyticsEvent.amount,
        AnalyticsEvent.user_email,
        AnalyticsEvent.device_type,
        AnalyticsEvent.browser,
        AnalyticsEvent.created_at,
    )

    raw_date = (log_date or "").strip()
    active_date_value = ""

    if clean_period == "day":
        try:
            target_d = datetime.strptime(raw_date, "%Y-%m-%d").date() if raw_date else today_date
        except ValueError:
            target_d = today_date
        active_date_value = target_d.isoformat()
        ist_start = datetime.combine(target_d, datetime.min.time())
        ist_end = ist_start + timedelta(days=1)
        log_q = log_q.filter(
            AnalyticsEvent.created_at >= (ist_start - IST_OFFSET),
            AnalyticsEvent.created_at < (ist_end - IST_OFFSET),
        )
    elif clean_period == "month":
        try:
            parsed_m = datetime.strptime(raw_date, "%Y-%m") if raw_date else datetime(today_date.year, today_date.month, 1)
            y, m = parsed_m.year, parsed_m.month
        except ValueError:
            y, m = today_date.year, today_date.month
        active_date_value = f"{y:04d}-{m:02d}"
        ist_start = datetime(y, m, 1)
        ist_end = datetime(y + 1, 1, 1) if m == 12 else datetime(y, m + 1, 1)
        log_q = log_q.filter(
            AnalyticsEvent.created_at >= (ist_start - IST_OFFSET),
            AnalyticsEvent.created_at < (ist_end - IST_OFFSET),
        )
    elif clean_period == "year":
        try:
            y = int(raw_date[:4]) if raw_date else today_date.year
            if y < 2020 or y > 2100:
                y = today_date.year
        except ValueError:
            y = today_date.year
        active_date_value = str(y)
        ist_start = datetime(y, 1, 1)
        ist_end = datetime(y + 1, 1, 1)
        log_q = log_q.filter(
            AnalyticsEvent.created_at >= (ist_start - IST_OFFSET),
            AnalyticsEvent.created_at < (ist_end - IST_OFFSET),
        )

    total_logs_count = log_q.count()
    log_rows = (
        log_q.order_by(AnalyticsEvent.created_at.desc())
        .offset(safe_offset)
        .limit(safe_limit)
        .all()
    )

    recent_logs = []
    for ev in log_rows:
        ist_dt = (ev.created_at or now_utc) + IST_OFFSET
        recent_logs.append({
            "id": ev.id,
            "type": ev.event_type,
            "page": ev.page_path or "/",
            "title": ev.item_title or "",
            "amount": ev.amount or 0,
            "email": ev.user_email or "Visitor",
            "device": ev.device_type or "-",
            "browser": ev.browser or "-",
            "time": ist_dt.strftime("%d %b %Y, %I:%M %p"),
        })

    range_labels = {
        1: "Today (Live)",
        7: "Last 7 Days",
        30: "Last 1 Month",
        60: "Last 2 Months",
        90: "Last 3 Months",
        365: "Last 1 Year",
    }

    return {
        "days": days,
        "range_label": range_labels.get(days, f"Last {days} Days"),
        "server_time_ist": now_ist.strftime("%d %b, %I:%M:%S %p IST"),
        "summary": {
            "total_visits": total_visits,
            "unique_visitors": len(unique_ips),
            "active_now": len(active_now_keys),
            "total_clicks": total_clicks,
            "total_downloads": total_downloads,
            "real_revenue": real_revenue,
            "real_orders": real_orders,
            "today_visits": today_bucket["visits"],
            "today_clicks": today_bucket["clicks"],
            "today_downloads": today_bucket["downloads"],
            "today_revenue": today_bucket["revenue"],
        },
        "daily_series": [daily_map[k] for k in ordered_dates],
        "monthly_series": [monthly_map[k] for k in ordered_months],
        "section_breakdown": [{"name": k, "count": v} for k, v in section_counts.items()],
        "device_stats": [{"name": k, "count": v} for k, v in device_counts.items()],
        "browser_stats": [{"name": k, "count": v} for k, v in browser_counts.items()],
        "top_items": top_items,
        "recent_logs": recent_logs,
        "activity_meta": {
            "period": clean_period,
            "date": active_date_value,
            "total": total_logs_count,
            "limit": safe_limit,
            "offset": safe_offset,
            "has_more": (safe_offset + len(recent_logs)) < total_logs_count,
        },
    }


init_creator_tables()
app.include_router(
    create_creators_router(
        get_verified_email=get_verified_email,
        admin_email=ADMIN_EMAIL,
        get_staff_admin_email=get_staff_admin_email,
    )
)