from fastapi import FastAPI, Depends, File, UploadFile, Request, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware
from authlib.integrations.starlette_client import OAuth
from dotenv import load_dotenv
import shutil
import os
import uuid
import razorpay
from pydantic import BaseModel

import models
from database import engine, get_db

load_dotenv()
models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="BodhSetu API")

# ==========================================
# 1. Middlewares (CORS & Session)
# ==========================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    SessionMiddleware, 
    secret_key=os.getenv("SESSION_SECRET", "bodhsetu-super-secret-session-key")
)

# ==========================================
# 2. Image & File Upload के लिए फोल्डर सेटअप
# ==========================================
UPLOAD_DIR = "static/uploads/profiles"
NOTES_DIR = "static/uploads/notes"
BOOKS_PDF_DIR = "static/uploads/books/pdfs"
BOOKS_THUMB_DIR = "static/uploads/books/thumbnails"

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(NOTES_DIR, exist_ok=True) 
os.makedirs(BOOKS_PDF_DIR, exist_ok=True)   
os.makedirs(BOOKS_THUMB_DIR, exist_ok=True) 

app.mount("/static", StaticFiles(directory="static"), name="static")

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
    redirect_uri = "http://localhost:8000/api/auth/google/callback"
    return await oauth.google.authorize_redirect(request, redirect_uri, prompt="select_account")

@app.get("/api/auth/google/callback")
async def google_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.google.authorize_access_token(request)
        user_info = token.get('userinfo')
        
        email = user_info.get("email")
        name = user_info.get("name")

        existing_user = db.query(models.User).filter(models.User.email == email).first()
        if not existing_user:
            new_user = models.User(email=email, name=name)
            db.add(new_user)
            db.commit()
            
        return RedirectResponse(url=f"http://localhost:3000/?login=success&email={email}")
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/auth/facebook/login")
async def facebook_login(request: Request):
    redirect_uri = "http://localhost:8000/api/auth/facebook/callback"
    return await oauth.facebook.authorize_redirect(request, redirect_uri)

@app.get("/api/auth/facebook/callback")
async def facebook_callback(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.facebook.authorize_access_token(request)
        resp = await oauth.facebook.get('me?fields=id,name,email,picture', token=token)
        user_info = resp.json()
        
        email = user_info.get("email")
        name = user_info.get("name")
        
        existing_user = db.query(models.User).filter(models.User.email == email).first()
        if not existing_user:
            new_user = models.User(email=email, name=name)
            db.add(new_user)
            db.commit()
            
        return RedirectResponse(url=f"http://localhost:3000/?login=success&email={email}")
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/upload-profile/")
async def upload_profile_image(file: UploadFile = File(...)):
    file_ext = file.filename.split(".")[-1]
    new_filename = f"{uuid.uuid4()}.{file_ext}"
    file_path = os.path.join(UPLOAD_DIR, new_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    image_url = f"http://localhost:8000/static/uploads/profiles/{new_filename}"
    return {"message": "Upload successful", "image_url": image_url}


# ======= DATABASE PROFILE, STATS & UPGRADE LOGIC =======

@app.get("/api/user/profile/")
def get_user_profile(email: str = None, db: Session = Depends(get_db)):
    if not email:
        return {"error": "Email is required"}
        
    # टेबल में नए कॉलम जोड़ना (अगर नहीं हैं तो)
    try:
        db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_plan VARCHAR DEFAULT 'Free User'"))
        db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS downloads_count INTEGER DEFAULT 0"))
        db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS purchased_items JSON DEFAULT '[]'::json"))
        db.commit()
    except Exception:
        db.rollback()

    user = db.query(models.User).filter(models.User.email == email).first()
    
    if not user:
        return {"error": "User not found"}
        
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "profile_image": getattr(user, 'profile_image', None),
        "subscription": {
            "plan": getattr(user, 'subscription_plan', "Free User"),
            "validity": "Lifetime Access" if getattr(user, 'subscription_plan', "Free User") == "Premium Plan" else "Valid till 31 Dec 2026"
        },
        "stats": {
            "downloads": getattr(user, 'downloads_count', 0) or 0,
            "reviews": 0,
            "points": (getattr(user, 'downloads_count', 0) or 0) * 10
        },
        "purchased_notes": getattr(user, 'purchased_items', []) or []
    }

class DownloadRequest(BaseModel):
    email: str
    title: str
    size: str
    type: str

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
        # 1. डाउनलोड काउंट बढ़ाएँ
        current_count = getattr(user, 'downloads_count', 0) or 0
        user.downloads_count = current_count + 1
        
        # 2. खरीदी गई लिस्ट में जोड़ें
        current_items = getattr(user, 'purchased_items', []) or []
        
        # चेक करें कि क्या यह फाइल पहले से है
        already_downloaded = False
        for item in current_items:
            if isinstance(item, dict) and item.get('title') == data.title:
                already_downloaded = True
                break
                
        if not already_downloaded:
            from datetime import datetime
            new_item = {
                "title": data.title,
                "size": data.size,
                "time": datetime.now().strftime("%I:%M %p, %d %b"),
                "type": data.type
            }
            
            # JSON को अपडेट करने का सुरक्षित तरीका
            updated_items = list(current_items)
            updated_items.insert(0, new_item)
            
            # SQLAlchemy को बताने के लिए कि JSON कॉलम बदल गया है
            from sqlalchemy.orm.attributes import flag_modified
            user.purchased_items = updated_items
            flag_modified(user, "purchased_items")

        db.commit()
        db.refresh(user) # डेटाबेस से ताज़ा डेटा लाएँ
        
        return {"message": "Download recorded successfully", "new_count": user.downloads_count}
        
    except Exception as e:
        db.rollback()
        print("Error saving download:", str(e))
        return {"error": str(e)}

@app.post("/api/user/upgrade-premium/")
def upgrade_user_premium(email: str = None, db: Session = Depends(get_db)):
    if not email: return {"error": "Email required"}
    user = db.query(models.User).filter(models.User.email == email).first()
    if user:
        try:
            db.execute(text("UPDATE users SET subscription_plan = 'Premium Plan' WHERE id = :uid"), {"uid": user.id})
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
# 5. Admin PDF Upload, Delete & Notes Route
# ==========================================

@app.post("/api/admin/upload-note/")
async def admin_upload_note(
    title: str = Form(...), 
    subject: str = Form(...), 
    category: str = Form(...),
    price: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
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
        file_path=f"http://localhost:8000/static/uploads/notes/{new_filename}",
        file_size=file_size_mb,
        price=price
    )
    
    db.add(new_note)
    db.commit()
    db.refresh(new_note)
    
    return {"message": "PDF Uploaded Successfully", "note": new_note}

@app.delete("/api/admin/delete-note/{note_id}")
def delete_note(note_id: int, db: Session = Depends(get_db)):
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
# 6. Admin Books Upload, Delete & Get Routes
# ==========================================

@app.post("/api/admin/upload-book/")
async def admin_upload_book(
    title: str = Form(...), 
    category: str = Form(...),
    price: int = Form(...),
    thumbnail: UploadFile = File(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    thumb_ext = thumbnail.filename.split(".")[-1]
    new_thumb_name = f"{uuid.uuid4()}.{thumb_ext}"
    thumb_path = os.path.join(BOOKS_THUMB_DIR, new_thumb_name)
    with open(thumb_path, "wb") as buffer:
        shutil.copyfileobj(thumbnail.file, buffer)

    pdf_ext = file.filename.split(".")[-1]
    if pdf_ext.lower() != "pdf": return {"error": "Book must be a PDF file"}
    new_pdf_name = f"{uuid.uuid4()}.pdf"
    pdf_path = os.path.join(BOOKS_PDF_DIR, new_pdf_name)
    with open(pdf_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_size_mb = f"{round(os.path.getsize(pdf_path) / (1024 * 1024), 2)} MB"
    
    new_book = models.BookFile(
        title=title,
        category=category,
        thumbnail_path=f"http://localhost:8000/static/uploads/books/thumbnails/{new_thumb_name}",
        file_path=f"http://localhost:8000/static/uploads/books/pdfs/{new_pdf_name}",
        file_size=file_size_mb,
        price=price
    )
    db.add(new_book)
    db.commit()
    db.refresh(new_book)
    
    return {"message": "Book Uploaded Successfully", "book": new_book}

@app.get("/api/books/{category}")
def get_books_by_category(category: str, db: Session = Depends(get_db)):
    if category == "all":
        return db.query(models.BookFile).all()
    return db.query(models.BookFile).filter(models.BookFile.category == category).all()

@app.delete("/api/admin/delete-book/{book_id}")
def delete_book(book_id: int, db: Session = Depends(get_db)):
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if book:
        db.delete(book)
        db.commit()
        return {"message": "Book deleted successfully"}
    return {"error": "Not found"}

    # Razorpay dashboard se test keys yahan dalein
RAZORPAY_KEY_ID = "rzp_test_your_key_id" 
RAZORPAY_KEY_SECRET = "your_key_secret"

rzp_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

# 1. Order Create API (Frontend isko call karega popup kholne se pehle)
@app.post("/api/payment/create-order/")
def create_payment_order(email: str, amount: int):
    try:
        # Amount paise me hota hai (₹49 = 4900 paise)
        order_amount = amount * 100 
        order_currency = "INR"
        
        order = rzp_client.order.create({
            "amount": order_amount,
            "currency": order_currency,
            "receipt": f"receipt_{email}",
            "payment_capture": 1 # Auto capture
        })
        return {"order_id": order["id"], "amount": order_amount}
    except Exception as e:
        return {"error": str(e)}

# 2. Payment Verify API (Payment hone ke baad ye hit hoga)
class VerifyPaymentRequest(BaseModel):
    email: str
    razorpay_payment_id: str
    razorpay_order_id: str
    razorpay_signature: str
    item_title: str
    item_type: str # "premium", "note", ya "book"

@app.post("/api/payment/verify/")
def verify_payment(data: VerifyPaymentRequest, db: Session = Depends(get_db)):
    try:
        # Razorpay signature verify karna (Hackers se bachne ke liye)
        rzp_client.utility.verify_payment_signature({
            'razorpay_order_id': data.razorpay_order_id,
            'razorpay_payment_id': data.razorpay_payment_id,
            'razorpay_signature': data.razorpay_signature
        })
        
        # Agar verification pass ho gaya, toh DB update karein
        user = db.query(models.User).filter(models.User.email == data.email).first()
        if user:
            if data.item_type == "premium":
                db.execute(text("UPDATE users SET subscription_plan = 'Premium Plan' WHERE id = :uid"), {"uid": user.id})
            else:
                # Single item ke liye history me add karein
                current_items = getattr(user, 'purchased_items', []) or []
                updated_items = list(current_items)
                updated_items.insert(0, {"title": data.item_title, "type": data.item_type, "unlocked": True})
                from sqlalchemy.orm.attributes import flag_modified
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