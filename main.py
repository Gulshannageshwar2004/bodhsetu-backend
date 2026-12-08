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
from datetime import datetime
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
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://bodhsetu.in").rstrip("/")

models.Base.metadata.create_all(bind=engine)

# ==========================================
# 0. Safe DB Column Sync (Prevents UndefinedColumn)
# ==========================================
try:
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS profile_image VARCHAR;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_premium BOOLEAN DEFAULT FALSE;"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_plan VARCHAR DEFAULT 'Free User';"))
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
    allow_origins=[
        "https://bodhsetu-frontend.vercel.app",
        "https://www.bodhsetu.in",
        "https://bodhsetu.in",
        FRONTEND_URL,
    ],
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
        return payload.get("email")
    except Exception:
        return None


def get_verified_email(request: Request, query_token: str | None = None) -> str | None:
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else None
    if not token and query_token:
        token = query_token.strip()
    return verify_auth_token(token)


def verify_admin(request: Request):
    verified_email = get_verified_email(request)
    if not verified_email or verified_email != ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Unauthorized: Verified Admin token required")


def serialize_branch_note(note: models.Note) -> dict:
    is_prem = bool(getattr(note, "is_premium", False))
    return {
        "id": note.id,
        "title": note.title,
        "branch": note.branch,
        "is_premium": is_prem,
        "pages": getattr(note, "pages", 0),
        "price": getattr(note, "price", 0),
        "file_size": getattr(note, "file_size", "PDF"),
        "thumbnail_path": getattr(note, "thumbnail_path", None),
        # Hide direct PDF link for premium notes so Inspect/Network tab cannot leak it
        "pdf_link": None if is_prem else getattr(note, "pdf_link", None),
    }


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
    redirect_uri = f"{BACKEND_URL}/api/auth/google/callback"
    return await oauth.google.authorize_redirect(request, redirect_uri, prompt="select_account")


@app.get("/api/auth/google/callback")
async def google_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.google.authorize_access_token(request)
        user_info = token.get('userinfo') or {}
        email = user_info.get("email")
        name = user_info.get("name") or (email.split("@")[0] if email else "User")

        if email:
            existing_user = db.query(models.User).filter(models.User.email == email).first()
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()

        auth_token = create_auth_token(email) if email else ""
        return RedirectResponse(url=f"{FRONTEND_URL}/?login=success&email={email}&token={auth_token}")
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/auth/facebook/login")
async def facebook_login(request: Request):
    redirect_uri = f"{BACKEND_URL}/api/auth/facebook/callback"
    return await oauth.facebook.authorize_redirect(request, redirect_uri)


@app.get("/api/auth/facebook/callback")
async def facebook_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.facebook.authorize_access_token(request)
        resp = await oauth.facebook.get('me?fields=id,name,email,picture', token=token)
        user_info = resp.json()
        email = user_info.get("email")
        name = user_info.get("name") or (email.split("@")[0] if email else "User")

        if email:
            existing_user = db.query(models.User).filter(models.User.email == email).first()
            if not existing_user:
                new_user = models.User(email=email, name=name)
                db.add(new_user)
                db.commit()

        auth_token = create_auth_token(email) if email else ""
        return RedirectResponse(url=f"{FRONTEND_URL}/?login=success&email={email}&token={auth_token}")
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
async def upload_profile_image(file: UploadFile = File(...)):
    file_ext = file.filename.split(".")[-1]
    new_filename = f"{uuid.uuid4()}.{file_ext}"
    file_path = os.path.join(UPLOAD_DIR, new_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    image_url = f"{BACKEND_URL}/static/uploads/profiles/{new_filename}"
    return {"message": "Upload successful", "image_url": image_url}


# ======= DATABASE PROFILE, STATS & UPGRADE LOGIC =======
@app.get("/api/user/profile/")
def get_user_profile(email: str = None, db: Session = Depends(get_db)):
    if not email:
        return {"error": "Email is required"}

    user = db.query(models.User).filter(models.User.email == email).first()
    if not user:
        return {"error": "User not found"}

    plan = getattr(user, 'subscription_plan', "Free User") or "Free User"
    downloads = getattr(user, 'downloads_count', 0) or 0

    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "is_premium": bool(getattr(user, 'is_premium', False)),
        "profile_image": getattr(user, 'profile_image', None),
        "subscription": {
            "plan": plan,
            "validity": "Lifetime Access" if plan == "Premium Plan" else "Valid till 31 Dec 2026"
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
    user = db.query(models.User).filter(models.User.email == data.email).first()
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
    user = db.query(models.User).filter(models.User.email == email).first()
    if user:
        try:
            db.execute(
                text("UPDATE users SET subscription_plan = 'Premium Plan', is_premium = TRUE WHERE id = :uid"),
                {"uid": user.id}
            )
            db.commit()
            return {"message": "Premium Activated in Database!"}
        except Exception as e:
            db.rollback()
            return {"error": str(e)}
    return {"error": "User not found"}


@app.post("/api/user/update-name/")
async def update_user_name(email: str = None, new_name: str = None, db: Session = Depends(get_db)):
    if not email or not new_name:
        return {"error": "Email and new name required"}
    user = db.query(models.User).filter(models.User.email == email).first()
    if user:
        user.name = new_name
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
    file_ext = file.filename.split(".")[-1]
    if file_ext.lower() != "pdf":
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
# 6. Admin Books Upload & Delete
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
        # Safe thumbnail extension (Hindi/English/uppercase sab chalega)
        thumb_ext = os.path.splitext(thumbnail.filename or "")[1].strip().lower()
        if thumb_ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
            thumb_ext = ".jpg"
        new_thumb_name = f"{uuid.uuid4()}{thumb_ext}"
        thumb_path = os.path.join(BOOKS_THUMB_DIR, new_thumb_name)
        with open(thumb_path, "wb") as buffer:
            shutil.copyfileobj(thumbnail.file, buffer)

        # Safe PDF check (Hindi ya English filename, .pdf ya .PDF sab chalega)
        pdf_ext = os.path.splitext(file.filename or "")[1].strip().lower()
        if pdf_ext != ".pdf" and file.content_type != "application/pdf":
            return {"error": "Book must be a PDF file"}

        new_pdf_name = f"{uuid.uuid4()}.pdf"
        pdf_path = os.path.join(BOOKS_PDF_DIR, new_pdf_name)
        with open(pdf_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        file_size_mb = f"{round(os.path.getsize(pdf_path) / (1024 * 1024), 2)} MB"

        new_book = models.BookFile(
            title=title,
            category=category,
            thumbnail_path=f"{BACKEND_URL}/static/uploads/books/thumbnails/{new_thumb_name}",
            file_path=f"{BACKEND_URL}/static/uploads/books/pdfs/{new_pdf_name}",
            file_size=file_size_mb,
            price=price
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
        db.delete(book)
        db.commit()
        return {"message": "Book deleted successfully"}
    return {"error": "Not found"}


# ==========================================
# 7. Razorpay Integration
# ==========================================
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "rzp_test_your_key_id")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "your_key_secret")

rzp_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


@app.post("/api/payment/create-order/")
def create_payment_order(email: str, amount: int):
    try:
        order_amount = amount * 100
        order_currency = "INR"
        order = rzp_client.order.create({
            "amount": order_amount,
            "currency": order_currency,
            "receipt": f"receipt_{uuid.uuid4().hex[:8]}",
            "payment_capture": 1
        })
        return {"order_id": order["id"], "amount": order_amount}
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
        rzp_client.utility.verify_payment_signature({
            'razorpay_order_id': data.razorpay_order_id,
            'razorpay_payment_id': data.razorpay_payment_id,
            'razorpay_signature': data.razorpay_signature
        })

        user = db.query(models.User).filter(models.User.email == data.email).first()
        if user:
            if data.item_type == "premium":
                db.execute(
                    text("UPDATE users SET subscription_plan = 'Premium Plan', is_premium = TRUE WHERE id = :uid"),
                    {"uid": user.id}
                )
            else:
                current_items = getattr(user, 'purchased_items', []) or []
                updated_items = [{"title": data.item_title, "type": data.item_type, "unlocked": True}] + list(current_items)
                user.purchased_items = updated_items
                flag_modified(user, "purchased_items")

            db.commit()
            return {"message": "Payment Verified & Content Unlocked!"}
        return {"error": "User not found"}

    except razorpay.errors.SignatureVerificationError:
        return {"error": "Fake Payment Detected. Signature Mismatch!"}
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
            user = db.query(models.User).filter(
                func.lower(models.User.email) == verified_email
            ).first()
            if user:
                plan = (getattr(user, "subscription_plan", "") or "").strip().lower()
                if bool(getattr(user, "is_premium", False)) or "premium" in plan:
                    has_access = True
                else:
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

        note_kwargs = {
            "title": title,
            "branch": branch.lower(),
            "is_premium": is_premium,
            "pages": pages,
            "file_size": file_size_mb,
            "pdf_link": stored_pdf_link,
        }
        if hasattr(models.Note, "price"):
            note_kwargs["price"] = price if is_premium else 0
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
        db.delete(note)
        db.commit()
        return {"message": "Note deleted successfully!"}
    return {"error": "Note not found"}