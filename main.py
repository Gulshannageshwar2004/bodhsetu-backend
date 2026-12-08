from fastapi import FastAPI, Depends, File, UploadFile, Request, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from sqlalchemy.orm.attributes import flag_modified
from starlette.middleware.sessions import SessionMiddleware
from authlib.integrations.starlette_client import OAuth
from dotenv import load_dotenv
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse
import shutil
import os
import re
import uuid
import razorpay
from pydantic import BaseModel
import hmac, hashlib, base64, json, time

import models
from database import engine, get_db

load_dotenv()

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "gulasanak094@gmail.com").strip().lower()
BACKEND_URL = os.getenv("BACKEND_URL", "https://bodhsetu-backend.onrender.com").rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://www.bodhsetu.in").rstrip("/")

YEARLY_PREMIUM_PRICE = 2000
DEFAULT_HD_NOTE_PRICE = 59

ALLOWED_FRONTEND_ORIGINS = {
    "https://bodhsetu.in",
    "https://www.bodhsetu.in",
    "https://bodhsetu-frontend.vercel.app",
    FRONTEND_URL,
}

models.Base.metadata.create_all(bind=engine)

# ==========================================
# 0. Safe DB Column Sync (Prevents UndefinedColumn)
# ==========================================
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
        conn.execute(text(f"ALTER TABLE {models.Note.__tablename__} ADD COLUMN IF NOT EXISTS thumbnail_path VARCHAR;"))
except Exception as e:
    print("DB Column Sync Warning:", e)

app = FastAPI(title="BodhSetu API")

# ==========================================
# 1. Middlewares (CORS & Session)
# ==========================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(ALLOWED_FRONTEND_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "bodhsetu-super-secret-session-key")
)

# ==========================================
# 2. Image & File Upload Directory Setup
# ==========================================
UPLOAD_DIR = "static/uploads/profiles"
NOTES_DIR = "static/uploads/notes"
BRANCH_NOTES_DIR = "static/uploads/branch_notes"
BOOKS_PDF_DIR = "static/uploads/books/pdfs"
BOOKS_THUMB_DIR = "static/uploads/books/thumbnails"
BRANCH_NOTES_THUMB_DIR = "static/uploads/branch_notes/thumbnails"
PRIVATE_PREMIUM_DIR = "private_uploads/premium_notes"

for folder in [
    UPLOAD_DIR,
    NOTES_DIR,
    BRANCH_NOTES_DIR,
    BOOKS_PDF_DIR,
    BOOKS_THUMB_DIR,
    BRANCH_NOTES_THUMB_DIR,
    PRIVATE_PREMIUM_DIR,
]:
    os.makedirs(folder, exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")

AUTH_SECRET = os.getenv("AUTH_SECRET") or os.getenv("SESSION_SECRET", "bodhsetu-super-secret-session-key")


def get_safe_frontend_origin(request: Request) -> str:
    candidate = request.query_params.get("origin") or request.headers.get("referer") or ""
    if candidate:
        parsed = urlparse(candidate)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
            if origin in ALLOWED_FRONTEND_ORIGINS:
                return origin
    return FRONTEND_URL


def create_auth_token(email: str) -> str:
    payload = {
        "email": email.strip().lower(),
        "exp": int(time.time()) + (60 * 60 * 24 * 30),  # 30 days valid
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    signature = hmac.new(AUTH_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_auth_token(token: str | None) -> str | None:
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
        return (payload.get("email") or "").strip().lower() or None
    except Exception:
        return None


def get_verified_email(request: Request, query_token: str | None = None) -> str | None:
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    if not token and query_token:
        token = query_token.strip()
    return verify_auth_token(token)


def verify_admin(request: Request) -> str:
    verified_email = get_verified_email(request)
    if not verified_email or verified_email != ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Unauthorized: Verified Admin token required")
    return verified_email


def get_user_by_email(db: Session, email: str | None):
    if not email:
        return None
    return db.query(models.User).filter(
        func.lower(models.User.email) == email.strip().lower()
    ).first()


def get_user_premium_expiry(db: Session, user_id: int) -> datetime | None:
    try:
        row = db.execute(
            text("SELECT premium_expires_at FROM users WHERE id = :uid"),
            {"uid": user_id}
        ).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def user_has_active_premium(db: Session, user: models.User | None) -> bool:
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


def safe_remove_file(path: str | None):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


# ==========================================
# 3. OAuth Setup (Google & Facebook)
# ==========================================
oauth = OAuth()

oauth.register(
    name='google',
    client_id=os.getenv('GOOGLE_CLIENT_ID'),
    client_secret=os.getenv('GOOGLE_CLIENT_SECRET'),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile', 'timeout': 30.0}
)

oauth.register(
    name='facebook',
    client_id=os.getenv('FACEBOOK_CLIENT_ID'),
    client_secret=os.getenv('FACEBOOK_CLIENT_SECRET'),
    api_base_url='https://graph.facebook.com/v12.0/',
    access_token_url='https://graph.facebook.com/v12.0/oauth/access_token',
    authorize_url='https://www.facebook.com/v12.0/dialog/oauth',
    client_kwargs={'scope': 'email public_profile'}
)

# ==========================================
# 4. API Routes (Auth, Users & Profile)
# ==========================================
@app.get("/")
def read_root():
    return {"status": "Success", "message": "BodhSetu Secure PostgreSQL Backend is Live!"}


@app.get("/api/auth/google/login")
async def google_login(request: Request):
    # Remember exact domain (bodhsetu.in or www.bodhsetu.in) so token saves on the SAME domain
    request.session["post_login_origin"] = get_safe_frontend_origin(request)
    redirect_uri = f"{BACKEND_URL}/api/auth/google/callback"
    return await oauth.google.authorize_redirect(request, redirect_uri, prompt="select_account")


@app.get("/api/auth/google/callback")
async def google_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.google.authorize_access_token(request)
        user_info = token.get('userinfo') or {}
        raw_email = user_info.get("email")
        email = raw_email.strip().lower() if raw_email else None
        name = user_info.get("name") or (email.split("@")[0] if email else "User")

        if email:
            existing_user = get_user_by_email(db, email)
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()

        auth_token = create_auth_token(email) if email else ""
        target_origin = request.session.pop("post_login_origin", FRONTEND_URL)
        if target_origin not in ALLOWED_FRONTEND_ORIGINS:
            target_origin = FRONTEND_URL

        qs = urlencode({"login": "success", "email": email or "", "token": auth_token})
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
        resp = await oauth.facebook.get('me?fields=id,name,email,picture', token=token)
        user_info = resp.json()
        raw_email = user_info.get("email")
        email = raw_email.strip().lower() if raw_email else None
        name = user_info.get("name") or (email.split("@")[0] if email else "User")

        if email:
            existing_user = get_user_by_email(db, email)
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()

        auth_token = create_auth_token(email) if email else ""
        target_origin = request.session.pop("post_login_origin", FRONTEND_URL)
        if target_origin not in ALLOWED_FRONTEND_ORIGINS:
            target_origin = FRONTEND_URL

        qs = urlencode({"login": "success", "email": email or "", "token": auth_token})
        return RedirectResponse(url=f"{target_origin}/?{qs}")
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/auth/me")
def get_current_user_auth(request: Request):
    verified_email = get_verified_email(request)
    if not verified_email:
        return {"authenticated": False, "email": None, "is_admin": False}
    return {
        "authenticated": True,
        "email": verified_email,
        "is_admin": verified_email == ADMIN_EMAIL
    }


@app.post("/api/upload-profile/")
async def upload_profile_image(
    file: UploadFile = File(...),
    email: str | None = Form(None),
    db: Session = Depends(get_db)
):
    ext = os.path.splitext(file.filename or "")[1].strip().lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        ext = ".jpg"
    new_filename = f"{uuid.uuid4()}{ext}"
    file_path = os.path.join(UPLOAD_DIR, new_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    image_url = f"{BACKEND_URL}/static/uploads/profiles/{new_filename}"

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
    plan = (getattr(user, 'subscription_plan', None) or "Free User") if active_premium else "Free User"
    downloads = getattr(user, 'downloads_count', 0) or 0

    if active_premium:
        validity_text = f"Valid till {expires_at.strftime('%d %b %Y')}" if expires_at else "1 Year Access"
    else:
        validity_text = "Free Access (Books & Short Notes)"

    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "is_premium": active_premium,
        "profile_image": getattr(user, 'profile_image', None),
        "subscription": {
            "plan": plan,
            "validity": validity_text
        },
        "stats": {
            "downloads": downloads,
            "reviews": 0,
            "points": downloads * 10
        },
        "purchased_notes": getattr(user, 'purchased_items', []) or []
    }


class DownloadRequest(BaseModel):
    email: str
    title: str
    size: str
    type: str


@app.post("/api/user/record-download/")
async def record_download(data: DownloadRequest, db: Session = Depends(get_db)):
    user = get_user_by_email(db, data.email)
    if not user:
        return {"error": "User not found"}

    try:
        current_count = getattr(user, 'downloads_count', 0) or 0
        user.downloads_count = current_count + 1

        current_items = getattr(user, 'purchased_items', []) or []
        already_downloaded = any(
            isinstance(item, dict) and item.get('title') == data.title
            for item in current_items
        )

        if not already_downloaded:
            new_item = {
                "title": data.title,
                "size": data.size,
                "time": datetime.now().strftime("%I:%M %p, %d %b"),
                "type": data.type
            }
            updated_items = [new_item] + list(current_items)
            user.purchased_items = updated_items
            flag_modified(user, "purchased_items")

        db.commit()
        db.refresh(user)
        return {"message": "Download recorded successfully", "new_count": user.downloads_count}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


@app.post("/api/user/upgrade-premium/")
def upgrade_user_premium(request: Request, email: str = None, db: Session = Depends(get_db)):
    # Secured: Only verified Admin can manually upgrade a user (regular users upgrade via Razorpay verify)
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
    user = get_user_by_email(db, email)
    if user:
        user.name = new_name.strip()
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
    admin_email: str = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    file_ext = os.path.splitext(file.filename or "")[1].strip().lower()
    if file_ext != ".pdf" and file.content_type != "application/pdf":
        return {"error": "Only PDF files are allowed"}

    new_filename = f"{uuid.uuid4()}.pdf"
    file_path = os.path.join(NOTES_DIR, new_filename)

    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_size_mb = f"{round(os.path.getsize(file_path) / (1024 * 1024), 2)} MB"

    new_note = models.NoteFile(
        title=title,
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
        db.delete(note)
        db.commit()
        return {"message": "Deleted successfully"}
    return {"error": "Not found"}


@app.get("/api/notes/{subject}")
def get_notes_by_subject(subject: str, db: Session = Depends(get_db)):
    notes = db.query(models.NoteFile).filter(models.NoteFile.subject == subject).all()
    return notes


# ==========================================
# 6. Admin Books Upload & Delete (100% Free)
# ==========================================
@app.post("/api/admin/upload-book/")
async def admin_upload_book(
    request: Request,
    title: str = Form(...),
    category: str = Form(...),
    price: int = Form(0),
    admin_email: str = Form(None),
    thumbnail: UploadFile = File(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    try:
        thumb_ext = os.path.splitext(thumbnail.filename or "")[1].strip().lower()
        if thumb_ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
            thumb_ext = ".jpg"
        new_thumb_name = f"{uuid.uuid4()}{thumb_ext}"
        thumb_path = os.path.join(BOOKS_THUMB_DIR, new_thumb_name)
        with open(thumb_path, "wb") as buffer:
            shutil.copyfileobj(thumbnail.file, buffer)

        pdf_ext = os.path.splitext(file.filename or "")[1].strip().lower()
        if pdf_ext != ".pdf" and file.content_type != "application/pdf":
            return {"error": "Book must be a PDF file"}

        new_pdf_name = f"{uuid.uuid4()}.pdf"
        pdf_path = os.path.join(BOOKS_PDF_DIR, new_pdf_name)
        with open(pdf_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        file_size_mb = f"{round(os.path.getsize(pdf_path) / (1024 * 1024), 2)} MB"

        new_book = models.BookFile(
            title=title.strip(),
            category=category,
            thumbnail_path=f"{BACKEND_URL}/static/uploads/books/thumbnails/{new_thumb_name}",
            file_path=f"{BACKEND_URL}/static/uploads/books/pdfs/{new_pdf_name}",
            file_size=file_size_mb,
            price=0  # Books are always 100% Free
        )
        db.add(new_book)
        db.commit()
        db.refresh(new_book)
        return {"message": "Book Uploaded Successfully", "book": new_book}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Upload error: {str(e)}"}


@app.get("/api/books/{category}")
def get_books_by_category(category: str, db: Session = Depends(get_db)):
    if category == "all":
        return db.query(models.BookFile).all()
    return db.query(models.BookFile).filter(models.BookFile.category == category).all()


@app.delete("/api/admin/delete-book/{book_id}")
def delete_book(book_id: int, request: Request, admin_email: str = None, db: Session = Depends(get_db)):
    verify_admin(request)
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if book:
        if getattr(book, "file_path", None):
            safe_remove_file(os.path.join(BOOKS_PDF_DIR, os.path.basename(book.file_path)))
        if getattr(book, "thumbnail_path", None):
            safe_remove_file(os.path.join(BOOKS_THUMB_DIR, os.path.basename(book.thumbnail_path)))
        db.delete(book)
        db.commit()
        return {"message": "Book deleted successfully"}
    return {"error": "Not found"}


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


def resolve_expected_price(db: Session, item_type: str, item_title: str | None, fallback_amount: int = 0) -> int:
    t = (item_type or "").strip().lower()
    if t == "premium":
        return YEARLY_PREMIUM_PRICE

    if item_title:
        note = db.query(models.Note).filter(
            func.lower(models.Note.title) == item_title.strip().lower()
        ).first()
        if note and (getattr(note, "price", 0) or 0) > 0:
            return int(note.price)

    # Backwards-compatible safeguard if old frontend didn't pass item_type
    if fallback_amount >= YEARLY_PREMIUM_PRICE:
        return YEARLY_PREMIUM_PRICE
    return DEFAULT_HD_NOTE_PRICE


@app.post("/api/payment/create-order/")
def create_payment_order(
    email: str,
    amount: int = 0,
    item_type: str = "",
    item_title: str | None = None,
    db: Session = Depends(get_db)
):
    try:
        client = get_razorpay_client()
        inferred_type = item_type or ("premium" if amount >= YEARLY_PREMIUM_PRICE else "note")
        final_rupees = resolve_expected_price(db, inferred_type, item_title, fallback_amount=amount)
        order_amount = final_rupees * 100

        order = client.order.create({
            "amount": order_amount,
            "currency": "INR",
            "receipt": f"receipt_{uuid.uuid4().hex[:8]}",
            "payment_capture": 1,
            "notes": {
                "email": email.strip().lower(),
                "item_type": inferred_type,
                "item_title": (item_title or "")[:100],
            }
        })
        return {
            "order_id": order["id"],
            "amount": order_amount,
            "key_id": RAZORPAY_KEY_ID,
        }
    except HTTPException as he:
        return {"error": he.detail}
    except Exception as e:
        return {"error": str(e)}


class VerifyPaymentRequest(BaseModel):
    email: str
    razorpay_payment_id: str
    razorpay_order_id: str
    razorpay_signature: str
    item_title: str
    item_type: str


@app.post("/api/payment/verify/")
def verify_payment(data: VerifyPaymentRequest, db: Session = Depends(get_db)):
    try:
        client = get_razorpay_client()

        # 1. Cryptographic signature check
        client.utility.verify_payment_signature({
            'razorpay_order_id': data.razorpay_order_id,
            'razorpay_payment_id': data.razorpay_payment_id,
            'razorpay_signature': data.razorpay_signature
        })

        # 2. Server-side amount verification (blocks ₹1 tampering)
        rzp_order = client.order.fetch(data.razorpay_order_id)
        paid_paise = int(rzp_order.get("amount", 0))
        expected_rupees = resolve_expected_price(db, data.item_type, data.item_title)
        if paid_paise < expected_rupees * 100:
            return {"error": f"Payment amount mismatch! Expected ₹{expected_rupees}."}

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
            current_items = getattr(user, 'purchased_items', []) or []
            norm_title = data.item_title.strip().lower()
            already_unlocked = any(
                isinstance(item, dict)
                and bool(item.get("unlocked"))
                and (item.get("title") or "").strip().lower() == norm_title
                for item in current_items
            )
            if not already_unlocked:
                updated_items = [{
                    "title": data.item_title.strip(),
                    "type": data.item_type,
                    "unlocked": True,
                    "payment_id": data.razorpay_payment_id,
                    "time": datetime.now().strftime("%I:%M %p, %d %b"),
                    "size": "HD PDF",
                }] + list(current_items)
                user.purchased_items = updated_items
                flag_modified(user, "purchased_items")

        db.commit()
        return {"message": "Payment Verified & Content Unlocked!"}

    except razorpay.errors.SignatureVerificationError:
        return {"error": "Fake Payment Detected. Signature Mismatch!"}
    except HTTPException as he:
        return {"error": he.detail}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


# ==========================================
# 8. Freemium Branch Notes API (Secure Download, GET, Upload, DELETE)
# ==========================================
@app.get("/api/branch-notes/download/{note_id}")
def download_branch_note(
    note_id: int,
    request: Request,
    token: str | None = None,
    db: Session = Depends(get_db)
):
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")

    # If Premium note, verify signed token & paid access or Admin
    if bool(getattr(note, "is_premium", False)):
        verified_email = get_verified_email(request, query_token=token)
        if not verified_email:
            raise HTTPException(status_code=401, detail="Login required to download premium notes")

        has_access = verified_email == ADMIN_EMAIL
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

    # Resolve file path safely (supports both new private files & older static files)
    pdf_ref = getattr(note, "pdf_link", "") or ""
    if pdf_ref.startswith("private:"):
        safe_fname = os.path.basename(pdf_ref.replace("private:", "", 1))
        file_path = os.path.join(PRIVATE_PREMIUM_DIR, safe_fname)
    else:
        safe_fname = os.path.basename(pdf_ref)
        file_path = os.path.join(BRANCH_NOTES_DIR, safe_fname)

    if not safe_fname or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="PDF file not found on server")

    clean_title = re.sub(r"[^a-zA-Z0-9_\- ]+", "", note.title or "note").strip() or "note"
    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{clean_title}.pdf"'}
    )


@app.get("/api/branch-notes/{branch}/{type}")
def get_branch_notes(branch: str, type: str, db: Session = Depends(get_db)):
    is_premium = True if type.lower() == "premium" else False
    notes = db.query(models.Note).filter(
        models.Note.branch == branch.lower(),
        models.Note.is_premium == is_premium
    ).all()
    return [serialize_branch_note(n) for n in notes]


@app.post("/api/branch-notes/upload/")
async def upload_branch_note_pdf(
    request: Request,
    title: str = Form(...),
    branch: str = Form(...),
    note_type: str = Form(...),  # "free" or "premium"
    pages: int = Form(0),
    price: int = Form(0),
    admin_email: str = Form(None),
    thumbnail: UploadFile | None = File(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    verify_admin(request)
    try:
        file_ext = os.path.splitext(file.filename or "")[1].strip().lower()
        if file_ext != ".pdf" and file.content_type != "application/pdf":
            return {"error": "Only PDF files are allowed"}

        is_premium = True if note_type.lower() == "premium" else False
        new_filename = f"{uuid.uuid4()}.pdf"

        # Premium PDFs go into PRIVATE folder; Free PDFs stay in static/
        if is_premium:
            file_path = os.path.join(PRIVATE_PREMIUM_DIR, new_filename)
            stored_pdf_link = f"private:{new_filename}"
        else:
            file_path = os.path.join(BRANCH_NOTES_DIR, new_filename)
            stored_pdf_link = f"{BACKEND_URL}/static/uploads/branch_notes/{new_filename}"

        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        thumb_url = None
        if thumbnail and thumbnail.filename:
            thumb_ext = os.path.splitext(thumbnail.filename)[1].strip().lower()
            if thumb_ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
                thumb_ext = ".jpg"
            new_thumb_name = f"{uuid.uuid4()}{thumb_ext}"
            thumb_path = os.path.join(BRANCH_NOTES_THUMB_DIR, new_thumb_name)
            with open(thumb_path, "wb") as buffer:
                shutil.copyfileobj(thumbnail.file, buffer)
            thumb_url = f"{BACKEND_URL}/static/uploads/branch_notes/thumbnails/{new_thumb_name}"

        file_size_mb = f"{round(os.path.getsize(file_path) / (1024 * 1024), 2)} MB"
        final_price = (price if price > 0 else DEFAULT_HD_NOTE_PRICE) if is_premium else 0

        note_kwargs = {
            "title": title.strip(),
            "branch": branch.lower(),
            "is_premium": is_premium,
            "pages": pages,
            "file_size": file_size_mb,
            "pdf_link": stored_pdf_link,
        }
        if hasattr(models.Note, "price"):
            note_kwargs["price"] = final_price
        if hasattr(models.Note, "thumbnail_path"):
            note_kwargs["thumbnail_path"] = thumb_url

        new_note = models.Note(**note_kwargs)
        db.add(new_note)
        db.commit()
        db.refresh(new_note)
        return serialize_branch_note(new_note)
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        return {"error": f"Upload error: {str(e)}"}


@app.delete("/api/branch-notes/{note_id}")
def delete_branch_note(note_id: int, request: Request, admin_email: str = None, db: Session = Depends(get_db)):
    verify_admin(request)
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if note:
        pdf_ref = getattr(note, "pdf_link", "") or ""
        if pdf_ref.startswith("private:"):
            safe_remove_file(os.path.join(PRIVATE_PREMIUM_DIR, os.path.basename(pdf_ref.replace("private:", "", 1))))
        elif pdf_ref:
            safe_remove_file(os.path.join(BRANCH_NOTES_DIR, os.path.basename(pdf_ref)))
        if getattr(note, "thumbnail_path", None):
            safe_remove_file(os.path.join(BRANCH_NOTES_THUMB_DIR, os.path.basename(note.thumbnail_path)))
        db.delete(note)
        db.commit()
        return {"message": "Note deleted successfully!"}
    return {"error": "Note not found"}