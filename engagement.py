import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, text
from sqlalchemy.orm import Session

import models
from database import SessionLocal, engine

IST = timezone(timedelta(hours=5, minutes=30))
router = APIRouter()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _now_ist():
    return datetime.now(IST).replace(tzinfo=None)


# ==================== DATABASE TABLES ====================

class UserReview(models.Base):
    __tablename__ = "user_reviews"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String, unique=True, index=True, nullable=False)
    user_name = Column(String, nullable=False, default="BodhSetu Student")
    user_avatar = Column(Text, nullable=True)
    rating = Column(Integer, nullable=False)  # Overall 1 to 5
    books_rating = Column(Integer, nullable=False, default=5)
    notes_rating = Column(Integer, nullable=False, default=5)
    website_rating = Column(Integer, nullable=False, default=5)
    tags = Column(String, nullable=True, default="")
    feedback = Column(Text, nullable=True, default="")
    is_premium = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_now_ist)
    updated_at = Column(DateTime, default=_now_ist)


class UserProfileExtra(models.Base):
    __tablename__ = "user_profile_extras"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String, unique=True, index=True, nullable=False)
    display_email = Column(String, nullable=True, default="")
    mobile = Column(String(24), nullable=True, default="")
    college = Column(String(160), nullable=True, default="")
    branch = Column(String(80), nullable=True, default="")
    bio = Column(Text, nullable=True, default="")
    updated_at = Column(DateTime, default=_now_ist)


class UserSavedItem(models.Base):
    __tablename__ = "user_saved_items"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String, index=True, nullable=False)
    list_type = Column(String(20), nullable=False, default="saved")  # "wishlist" or "saved"
    item_kind = Column(String(30), nullable=False, default="book")   # "book", "note", "pyq"
    item_id = Column(Integer, nullable=False, default=0)
    title = Column(String(255), nullable=False)
    category = Column(String(100), nullable=True, default="")
    thumbnail_url = Column(Text, nullable=True, default="")
    target_url = Column(Text, nullable=True, default="")
    created_at = Column(DateTime, default=_now_ist)


class UserActivityLog(models.Base):
    __tablename__ = "user_activity_logs"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String, index=True, nullable=False)
    action_type = Column(String(24), nullable=False, default="visit")  # "visit", "read", "download"
    item_kind = Column(String(30), nullable=False, default="page")     # "book", "note", "pyq", "page"
    item_id = Column(Integer, nullable=False, default=0)
    title = Column(String(255), nullable=False)
    url = Column(Text, nullable=True, default="")
    created_at = Column(DateTime, default=_now_ist)


# Safe auto-create + additive column migration (SQLAlchemy 2.x compatible)
def _sync_engagement_schema():
    for tbl in (
        UserReview.__table__,
        UserProfileExtra.__table__,
        UserSavedItem.__table__,
        UserActivityLog.__table__,
    ):
        try:
            tbl.create(bind=engine, checkfirst=True)
        except Exception as e:
            print(f"Table Sync Warning ({tbl.name}):", e)

    alter_statements = [
        "ALTER TABLE user_reviews ADD COLUMN IF NOT EXISTS books_rating INTEGER DEFAULT 5",
        "ALTER TABLE user_reviews ADD COLUMN IF NOT EXISTS notes_rating INTEGER DEFAULT 5",
        "ALTER TABLE user_reviews ADD COLUMN IF NOT EXISTS website_rating INTEGER DEFAULT 5",
    ]
    for stmt in alter_statements:
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception:
            pass


_sync_engagement_schema()


# ==================== HELPERS ====================

def _user_is_premium(user) -> bool:
    if not user:
        return False
    if bool(getattr(user, "is_premium", False)):
        return True
    plan = str(
        getattr(user, "subscription_plan", "")
        or getattr(user, "plan", "")
        or ""
    ).lower()
    return "premium" in plan or "yearly" in plan


def _format_ist_date(dt_val) -> str:
    if not dt_val:
        return "-"
    try:
        if isinstance(dt_val, str):
            dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
        return dt_val.strftime("%d %b %Y")
    except Exception:
        return str(dt_val)[:10]


def _format_ist_datetime(dt_val) -> str:
    if not dt_val:
        return "-"
    try:
        if isinstance(dt_val, str):
            dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
        return dt_val.strftime("%d %b, %I:%M %p")
    except Exception:
        return str(dt_val)[:16]


def _clamp_star(val: Optional[int], default: int = 5) -> int:
    try:
        n = int(val if val is not None else default)
        return max(1, min(5, n))
    except Exception:
        return default


def _is_admin_email(email: str, db: Session) -> bool:
    clean = (email or "").strip().lower()
    if not clean:
        return False
    env_admins = {
        e.strip().lower()
        for e in (
            os.getenv("ADMIN_EMAIL", "")
            + ","
            + os.getenv("ADMIN_EMAILS", "")
        ).split(",")
        if e.strip()
    }
    if clean in env_admins:
        return True
    user = db.query(models.User).filter(models.User.email == clean).first()
    if user and (
        bool(getattr(user, "is_admin", False))
        or str(getattr(user, "role", "")).lower() == "admin"
    ):
        return True
    return False


# ==================== PAYLOAD MODELS ====================

class ReviewSubmitPayload(BaseModel):
    email: str
    rating: Optional[int] = None
    books_rating: Optional[int] = 5
    notes_rating: Optional[int] = 5
    website_rating: Optional[int] = 5
    feedback: Optional[str] = ""
    tags: Optional[str] = ""


class ProfileUpdatePayload(BaseModel):
    email: str
    name: Optional[str] = None
    display_email: Optional[str] = None
    mobile: Optional[str] = None
    college: Optional[str] = None
    branch: Optional[str] = None
    bio: Optional[str] = None


class SavedItemPayload(BaseModel):
    email: str
    list_type: str = "saved"  # "wishlist" or "saved"
    item_kind: str = "book"   # "book", "note", "pyq"
    item_id: int = 0
    title: str
    category: Optional[str] = ""
    thumbnail_url: Optional[str] = ""
    target_url: Optional[str] = ""


class ActivityLogPayload(BaseModel):
    email: str
    action_type: str = "visit"  # "visit", "read", "download"
    item_kind: str = "page"     # "book", "note", "pyq", "page"
    item_id: int = 0
    title: str
    url: Optional[str] = ""


# ==================== REVIEWS & ADMIN MODERATION ====================

@router.post("/api/reviews/submit")
def submit_review(payload: ReviewSubmitPayload, db: Session = Depends(get_db)):
    email = (payload.email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Login required to submit review")

    user = db.query(models.User).filter(models.User.email == email).first()
    if not user:
        raise HTTPException(
            status_code=401, detail="Only registered logged-in users can submit a review"
        )

    b_star = _clamp_star(payload.books_rating, 5)
    n_star = _clamp_star(payload.notes_rating, 5)
    w_star = _clamp_star(payload.website_rating, 5)
    overall = (
        _clamp_star(payload.rating, 5)
        if payload.rating is not None
        else max(1, min(5, round((b_star + n_star + w_star) / 3)))
    )

    clean_feedback = (payload.feedback or "").strip()[:600]
    clean_tags = (payload.tags or "").strip()[:220]
    now_ist = _now_ist()
    user_name = getattr(user, "name", None) or email.split("@")[0]
    user_avatar = getattr(user, "profile_image", None)
    is_prem = _user_is_premium(user)

    existing = db.query(UserReview).filter(UserReview.user_email == email).first()
    is_first_review = existing is None

    if existing:
        existing.rating = overall
        existing.books_rating = b_star
        existing.notes_rating = n_star
        existing.website_rating = w_star
        existing.feedback = clean_feedback
        existing.tags = clean_tags
        existing.user_name = user_name
        existing.user_avatar = user_avatar
        existing.is_premium = is_prem
        existing.updated_at = now_ist
    else:
        db.add(
            UserReview(
                user_email=email,
                user_name=user_name,
                user_avatar=user_avatar,
                rating=overall,
                books_rating=b_star,
                notes_rating=n_star,
                website_rating=w_star,
                tags=clean_tags,
                feedback=clean_feedback,
                is_premium=is_prem,
                created_at=now_ist,
                updated_at=now_ist,
            )
        )
        if hasattr(user, "reviews"):
            user.reviews = int(getattr(user, "reviews", 0) or 0) + 1
        if hasattr(user, "points"):
            user.points = int(getattr(user, "points", 0) or 0) + 20

    db.commit()
    return {
        "message": "Thank you for your feedback! 🎉",
        "reward_points": 20 if is_first_review else 0,
        "updated": not is_first_review,
        "overall_rating": overall,
    }


@router.get("/api/reviews/my-status")
def get_my_review_status(email: str, db: Session = Depends(get_db)):
    clean_email = (email or "").strip().lower()
    if not clean_email:
        return {"has_reviewed": False, "review": None}

    row = db.query(UserReview).filter(UserReview.user_email == clean_email).first()
    if not row:
        return {"has_reviewed": False, "review": None}

    return {
        "has_reviewed": True,
        "review": {
            "rating": int(row.rating or 5),
            "books_rating": int(row.books_rating or row.rating or 5),
            "notes_rating": int(row.notes_rating or row.rating or 5),
            "website_rating": int(row.website_rating or row.rating or 5),
            "feedback": row.feedback or "",
            "tags": row.tags or "",
            "updated_at": _format_ist_date(row.updated_at or row.created_at),
        },
    }


@router.get("/api/reviews/public")
def get_public_reviews(limit: int = 30, db: Session = Depends(get_db)):
    rows = db.query(UserReview).order_by(UserReview.updated_at.desc()).all()
    total = len(rows)
    distribution = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}

    rating_sum = 0
    books_sum = 0
    notes_sum = 0
    website_sum = 0

    for r in rows:
        star = _clamp_star(r.rating, 5)
        rating_sum += star
        books_sum += _clamp_star(r.books_rating, star)
        notes_sum += _clamp_star(r.notes_rating, star)
        website_sum += _clamp_star(r.website_rating, star)
        distribution[str(star)] += 1

    avg_rating = round(rating_sum / total, 1) if total > 0 else 0.0

    reviews_list = [
        {
            "id": r.id,
            "name": r.user_name or "Student",
            "avatar": r.user_avatar,
            "rating": int(r.rating or 5),
            "books_rating": int(r.books_rating or r.rating or 5),
            "notes_rating": int(r.notes_rating or r.rating or 5),
            "website_rating": int(r.website_rating or r.rating or 5),
            "tags": [t.strip() for t in (r.tags or "").split(",") if t.strip()],
            "feedback": r.feedback or "",
            "is_premium": bool(r.is_premium),
            "date": _format_ist_date(r.updated_at or r.created_at),
        }
        for r in rows[:limit]
    ]

    return {
        "average_rating": avg_rating,
        "category_averages": {
            "books": round(books_sum / total, 1) if total > 0 else 0.0,
            "notes": round(notes_sum / total, 1) if total > 0 else 0.0,
            "website": round(website_sum / total, 1) if total > 0 else 0.0,
        },
        "total_reviews": total,
        "distribution": distribution,
        "reviews": reviews_list,
    }


@router.get("/api/admin/reviews")
def get_admin_reviews(
    admin_email: str = Query(default=""), db: Session = Depends(get_db)
):
    rows = db.query(UserReview).order_by(UserReview.updated_at.desc()).all()
    total = len(rows)
    avg_overall = round(sum(int(r.rating or 5) for r in rows) / total, 1) if total else 0.0
    avg_books = round(sum(int(r.books_rating or r.rating or 5) for r in rows) / total, 1) if total else 0.0
    avg_notes = round(sum(int(r.notes_rating or r.rating or 5) for r in rows) / total, 1) if total else 0.0
    avg_website = round(sum(int(r.website_rating or r.rating or 5) for r in rows) / total, 1) if total else 0.0

    return {
        "summary": {
            "total": total,
            "overall": avg_overall,
            "books": avg_books,
            "notes": avg_notes,
            "website": avg_website,
        },
        "reviews": [
            {
                "id": r.id,
                "user_email": r.user_email,
                "user_name": r.user_name or "Student",
                "user_avatar": r.user_avatar,
                "rating": int(r.rating or 5),
                "books_rating": int(r.books_rating or r.rating or 5),
                "notes_rating": int(r.notes_rating or r.rating or 5),
                "website_rating": int(r.website_rating or r.rating or 5),
                "tags": [t.strip() for t in (r.tags or "").split(",") if t.strip()],
                "feedback": r.feedback or "",
                "is_premium": bool(r.is_premium),
                "date": _format_ist_datetime(r.updated_at or r.created_at),
            }
            for r in rows
        ],
    }


@router.delete("/api/admin/reviews/{review_id}")
def delete_admin_review(
    review_id: int,
    admin_email: str = Query(default=""),
    db: Session = Depends(get_db),
):
    if admin_email and not _is_admin_email(admin_email, db):
        raise HTTPException(status_code=403, detail="Admin access required")
    row = db.query(UserReview).filter(UserReview.id == review_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Review not found")
    db.delete(row)
    db.commit()
    return {"message": "Review deleted successfully"}


# ==================== LIVE SUMMARY + FULL PROFILE ====================

def _build_live_summary(user, clean_email: str, db: Session):
    is_prem = _user_is_premium(user)
    now_ist = _now_ist()

    expiry_dt = (
        getattr(user, "premium_expiry", None)
        or getattr(user, "subscription_expiry", None)
        or getattr(user, "plan_expiry", None)
        or getattr(user, "premium_until", None)
    )
    start_dt = (
        getattr(user, "premium_started_at", None)
        or getattr(user, "created_at", None)
        or now_ist
    )

    if isinstance(expiry_dt, str):
        try:
            expiry_dt = datetime.fromisoformat(
                expiry_dt.replace("Z", "+00:00")
            ).replace(tzinfo=None)
        except Exception:
            expiry_dt = None

    if is_prem and not expiry_dt:
        base_start = start_dt if isinstance(start_dt, datetime) else now_ist
        expiry_dt = base_start + timedelta(days=365)

    days_remaining = 0
    validity_percent = 0
    if is_prem and isinstance(expiry_dt, datetime):
        delta_days = (expiry_dt - now_ist).days
        days_remaining = max(0, delta_days)
        validity_percent = max(0, min(100, round((days_remaining / 365) * 100)))

    purchased_items = getattr(user, "purchased_items", None) or []
    if not isinstance(purchased_items, list):
        purchased_items = []

    books_used = 0
    free_notes_used = 0
    premium_notes_used = 0
    unlocked_single_notes = []

    for item in purchased_items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").lower()
        title = str(item.get("title") or "")
        if item.get("unlocked"):
            unlocked_single_notes.append(
                {
                    "title": title,
                    "time": item.get("time") or "-",
                    "type": item.get("type") or "Premium Note",
                }
            )
        if "book" in item_type:
            books_used += 1
        elif "premium" in item_type:
            premium_notes_used += 1
        elif "note" in item_type or "pyq" in item_type:
            free_notes_used += 1

    my_review = db.query(UserReview).filter(UserReview.user_email == clean_email).first()
    book_reviews_count = (
        db.query(BookReview).filter(BookReview.user_email == clean_email).count()
    )
    website_review_count = 1 if my_review else 0
    total_actual_reviews = website_review_count + book_reviews_count
    reviews_count = max(int(getattr(user, "reviews", 0) or 0), total_actual_reviews)

    total_downloads = int(getattr(user, "downloads", 0) or 0)
    if total_downloads == 0 and len(purchased_items) > 0:
        total_downloads = len(purchased_items)

    calc_points = (
        (total_downloads * 10)
        + (website_review_count * 20)
        + (book_reviews_count * 10)
    )
    points = max(int(getattr(user, "points", 0) or 0), calc_points)

    last_payment_amount = 499 if is_prem else 0
    try:
        pay_row = db.execute(
            text(
                "SELECT amount_inr, created_at FROM analytics_events "
                "WHERE event_type = 'payment' AND LOWER(user_email) = :em "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"em": clean_email},
        ).fetchone()
        if pay_row and pay_row[0]:
            last_payment_amount = int(pay_row[0])
    except Exception:
        pass

    return {
        "email": clean_email,
        "name": getattr(user, "name", None) or "Student",
        "is_premium": is_prem,
        "plan_name": "Yearly Premium Plan" if is_prem else "Free Student Plan",
        "amount_paid": last_payment_amount,
        "started_at": _format_ist_date(start_dt) if is_prem else "-",
        "expires_at": _format_ist_date(expiry_dt) if is_prem else "-",
        "days_remaining": days_remaining,
        "total_days": 365,
        "validity_percent": validity_percent,
        "stats": {
            "total_downloads": total_downloads,
            "books_used": books_used,
            "free_notes_used": free_notes_used,
            "premium_notes_used": premium_notes_used,
            "unlocked_notes_count": len(unlocked_single_notes),
            "reviews_count": reviews_count,
            "points": points,
        },
        "unlocked_notes": unlocked_single_notes[:15],
        "has_reviewed": my_review is not None,
        "my_rating": int(my_review.rating) if my_review else 0,
    }


@router.get("/api/user/live-summary")
def get_user_live_summary(email: str, db: Session = Depends(get_db)):
    clean_email = (email or "").strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail="Email required")
    user = db.query(models.User).filter(models.User.email == clean_email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return _build_live_summary(user, clean_email, db)


@router.get("/api/profile/full")
def get_full_profile(email: str, db: Session = Depends(get_db)):
    clean_email = (email or "").strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail="Email required")

    user = db.query(models.User).filter(models.User.email == clean_email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    extra = (
        db.query(UserProfileExtra)
        .filter(UserProfileExtra.user_email == clean_email)
        .first()
    )
    my_review = (
        db.query(UserReview).filter(UserReview.user_email == clean_email).first()
    )
    saved_rows = (
        db.query(UserSavedItem)
        .filter(UserSavedItem.user_email == clean_email)
        .order_by(UserSavedItem.created_at.desc())
        .all()
    )
    activity_rows = (
        db.query(UserActivityLog)
        .filter(UserActivityLog.user_email == clean_email)
        .order_by(UserActivityLog.created_at.desc())
        .limit(80)
        .all()
    )

    summary = _build_live_summary(user, clean_email, db)
    purchased_items = getattr(user, "purchased_items", None) or []
    if not isinstance(purchased_items, list):
        purchased_items = []

    wishlist = []
    saved_list = []
    for s in saved_rows:
        obj = {
            "id": s.id,
            "list_type": s.list_type,
            "item_kind": s.item_kind,
            "item_id": s.item_id,
            "title": s.title,
            "category": s.category or "",
            "thumbnail_url": s.thumbnail_url or "",
            "target_url": s.target_url or "",
            "date": _format_ist_date(s.created_at),
        }
        if s.list_type == "wishlist":
            wishlist.append(obj)
        else:
            saved_list.append(obj)

    visits_count = sum(1 for a in activity_rows if a.action_type == "visit")
    reads_count = sum(1 for a in activity_rows if a.action_type == "read")
    dl_logs_count = sum(1 for a in activity_rows if a.action_type == "download")

    return {
        "profile": {
            "login_email": clean_email,
            "display_email": (extra.display_email if extra and extra.display_email else clean_email),
            "name": getattr(user, "name", None) or "Student",
            "profile_image": getattr(user, "profile_image", None),
            "mobile": extra.mobile if extra else "",
            "college": extra.college if extra else "",
            "branch": extra.branch if extra else "",
            "bio": extra.bio if extra else "",
        },
        "summary": summary,
        "my_review": (
            {
                "rating": int(my_review.rating or 5),
                "books_rating": int(my_review.books_rating or my_review.rating or 5),
                "notes_rating": int(my_review.notes_rating or my_review.rating or 5),
                "website_rating": int(my_review.website_rating or my_review.rating or 5),
                "tags": [t.strip() for t in (my_review.tags or "").split(",") if t.strip()],
                "feedback": my_review.feedback or "",
                "updated_at": _format_ist_date(my_review.updated_at or my_review.created_at),
            }
            if my_review
            else None
        ),
        "wishlist": wishlist,
        "saved": saved_list,
        "downloads": purchased_items[:50],
        "activity_counts": {
            "visits": visits_count,
            "reads": reads_count,
            "downloads": max(summary["stats"]["total_downloads"], dl_logs_count),
        },
        "activities": [
            {
                "id": a.id,
                "action_type": a.action_type,
                "item_kind": a.item_kind,
                "item_id": a.item_id,
                "title": a.title,
                "url": a.url or "",
                "time": _format_ist_datetime(a.created_at),
            }
            for a in activity_rows
        ],
    }


@router.put("/api/profile/update")
def update_full_profile(payload: ProfileUpdatePayload, db: Session = Depends(get_db)):
    clean_email = (payload.email or "").strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail="Email required")

    user = db.query(models.User).filter(models.User.email == clean_email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if payload.name is not None and payload.name.strip():
        user.name = payload.name.strip()[:80]
        # Keep review display name in sync too
        rev = db.query(UserReview).filter(UserReview.user_email == clean_email).first()
        if rev:
            rev.user_name = user.name

    extra = (
        db.query(UserProfileExtra)
        .filter(UserProfileExtra.user_email == clean_email)
        .first()
    )
    if not extra:
        extra = UserProfileExtra(user_email=clean_email)
        db.add(extra)

    if payload.display_email is not None:
        extra.display_email = payload.display_email.strip()[:120]
    if payload.mobile is not None:
        extra.mobile = payload.mobile.strip()[:20]
    if payload.college is not None:
        extra.college = payload.college.strip()[:160]
    if payload.branch is not None:
        extra.branch = payload.branch.strip()[:80]
    if payload.bio is not None:
        extra.bio = payload.bio.strip()[:400]
    extra.updated_at = _now_ist()

    db.commit()
    return {
        "message": "Profile updated successfully! ✅",
        "name": getattr(user, "name", None),
        "display_email": extra.display_email or clean_email,
        "mobile": extra.mobile or "",
    }


@router.post("/api/profile/saved/toggle")
def toggle_saved_item(payload: SavedItemPayload, db: Session = Depends(get_db)):
    clean_email = (payload.email or "").strip().lower()
    if not clean_email:
        raise HTTPException(status_code=401, detail="Login required")

    list_type = "wishlist" if payload.list_type == "wishlist" else "saved"
    existing = (
        db.query(UserSavedItem)
        .filter(
            UserSavedItem.user_email == clean_email,
            UserSavedItem.list_type == list_type,
            UserSavedItem.item_kind == payload.item_kind,
            UserSavedItem.item_id == payload.item_id,
            UserSavedItem.title == payload.title,
        )
        .first()
    )

    if existing:
        db.delete(existing)
        db.commit()
        return {"saved": False, "list_type": list_type}

    db.add(
        UserSavedItem(
            user_email=clean_email,
            list_type=list_type,
            item_kind=payload.item_kind,
            item_id=payload.item_id,
            title=payload.title[:250],
            category=(payload.category or "")[:100],
            thumbnail_url=payload.thumbnail_url or "",
            target_url=payload.target_url or "",
            created_at=_now_ist(),
        )
    )
    db.commit()
    return {"saved": True, "list_type": list_type}


@router.post("/api/profile/activity/log")
def log_user_activity(payload: ActivityLogPayload, db: Session = Depends(get_db)):
    clean_email = (payload.email or "").strip().lower()
    if not clean_email:
        return {"ok": False}

    action = payload.action_type if payload.action_type in ("visit", "read", "download") else "visit"
    db.add(
        UserActivityLog(
            user_email=clean_email,
            action_type=action,
            item_kind=(payload.item_kind or "page")[:30],
            item_id=int(payload.item_id or 0),
            title=(payload.title or "BodhSetu")[:250],
            url=payload.url or "",
            created_at=_now_ist(),
        )
    )
    db.commit()
    return {"ok": True}


# ==================== BOOK DETAIL PAGE & BOOK-SPECIFIC REVIEWS ====================

class BookMeta(models.Base):
    __tablename__ = "book_meta"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    book_id = Column(Integer, unique=True, index=True, nullable=False)
    author = Column(String(160), nullable=True, default="")
    language = Column(String(60), nullable=True, default="Hindi / English")
    description = Column(Text, nullable=True, default="")
    updated_at = Column(DateTime, default=_now_ist)


class BookReview(models.Base):
    __tablename__ = "book_reviews"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    book_id = Column(Integer, index=True, nullable=False)
    user_email = Column(String, index=True, nullable=False)
    user_name = Column(String, nullable=False, default="BodhSetu Student")
    user_avatar = Column(Text, nullable=True)
    rating = Column(Integer, nullable=False, default=5)
    comment = Column(Text, nullable=True, default="")
    is_premium = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_now_ist)
    updated_at = Column(DateTime, default=_now_ist)


for _tbl in (BookMeta.__table__, BookReview.__table__):
    try:
        _tbl.create(bind=engine, checkfirst=True)
    except Exception as _e:
        print(f"Book Table Sync Warning ({_tbl.name}):", _e)


class BookReviewPayload(BaseModel):
    email: str
    rating: int = 5
    comment: Optional[str] = ""


class BookMetaPayload(BaseModel):
    admin_email: Optional[str] = ""
    author: Optional[str] = ""
    language: Optional[str] = ""
    description: Optional[str] = ""


def _default_book_description(title: str, category: str) -> str:
    cat = (category or "General Reading").strip()
    return (
        f"{title} ek popular {cat} e-book hai jo BodhSetu Digital Library mein "
        f"students ke liye 100% FREE available hai. Aap ise bina kisi charge ke "
        f"direct online padh sakte hain ya offline revision aur reading ke liye "
        f"clean PDF format mein download kar sakte hain."
    )


@router.get("/api/books/{book_id}/detail")
def get_book_detail(book_id: int, db: Session = Depends(get_db)):
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    meta = db.query(BookMeta).filter(BookMeta.book_id == book_id).first()
    title = getattr(book, "title", "Untitled Book") or "Untitled Book"
    category = getattr(book, "category", "E-Book") or "E-Book"

    description = (
        meta.description.strip()
        if meta and meta.description and meta.description.strip()
        else _default_book_description(title, category)
    )
    author = (meta.author.strip() if meta and meta.author else "") or "BodhSetu Library"
    language = (meta.language.strip() if meta and meta.language else "") or "Hindi / English"

    review_rows = (
        db.query(BookReview)
        .filter(BookReview.book_id == book_id)
        .order_by(BookReview.updated_at.desc())
        .all()
    )
    total_reviews = len(review_rows)
    distribution = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}
    rating_sum = 0
    for r in review_rows:
        star = _clamp_star(r.rating, 5)
        rating_sum += star
        distribution[str(star)] += 1

    avg_rating = round(rating_sum / total_reviews, 1) if total_reviews > 0 else 0.0

    # Related books (same category first, then other books)
    other_books = (
        db.query(models.BookFile)
        .filter(models.BookFile.id != book_id)
        .order_by(models.BookFile.id.desc())
        .all()
    )
    same_cat = [
        b for b in other_books
        if str(getattr(b, "category", "") or "").lower() == str(category).lower()
    ]
    diff_cat = [
        b for b in other_books
        if str(getattr(b, "category", "") or "").lower() != str(category).lower()
    ]
    related = (same_cat + diff_cat)[:6]

    return {
        "book": {
            "id": book.id,
            "title": title,
            "category": category,
            "thumbnail_path": getattr(book, "thumbnail_path", None) or "",
            "file_size": getattr(book, "file_size", None) or "PDF",
            "author": (getattr(book, "author", "") or "").strip() or author,
            "language": language,
            "description": (getattr(book, "description", "") or "").strip() or description,
            "price": 0,
        },
        "ratings": {
            "average": avg_rating,
            "total": total_reviews,
            "distribution": distribution,
        },
        "reviews": [
            {
                "id": r.id,
                "user_email": r.user_email,
                "name": r.user_name or "Student",
                "avatar": r.user_avatar,
                "rating": int(r.rating or 5),
                "comment": r.comment or "",
                "is_premium": bool(r.is_premium),
                "date": _format_ist_date(r.updated_at or r.created_at),
            }
            for r in review_rows[:40]
        ],
        "related_books": [
            {
                "id": b.id,
                "title": getattr(b, "title", "Book"),
                "category": getattr(b, "category", "") or "",
                "thumbnail_path": getattr(b, "thumbnail_path", None) or "",
                "file_size": getattr(b, "file_size", None) or "PDF",
            }
            for b in related
        ],
    }


@router.post("/api/books/{book_id}/reviews")
def submit_book_review(
    book_id: int,
    payload: BookReviewPayload,
    db: Session = Depends(get_db),
):
    email = (payload.email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Login required to review this book")

    user = db.query(models.User).filter(models.User.email == email).first()
    if not user:
        raise HTTPException(status_code=401, detail="Registered student login required")

    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    star = _clamp_star(payload.rating, 5)
    clean_comment = (payload.comment or "").strip()[:600]
    now_ist = _now_ist()
    user_name = getattr(user, "name", None) or email.split("@")[0]
    user_avatar = getattr(user, "profile_image", None)
    is_prem = _user_is_premium(user)

    existing = (
        db.query(BookReview)
        .filter(BookReview.book_id == book_id, BookReview.user_email == email)
        .first()
    )
    is_first = existing is None

    if existing:
        existing.rating = star
        existing.comment = clean_comment
        existing.user_name = user_name
        existing.user_avatar = user_avatar
        existing.is_premium = is_prem
        existing.updated_at = now_ist
    else:
        db.add(
            BookReview(
                book_id=book_id,
                user_email=email,
                user_name=user_name,
                user_avatar=user_avatar,
                rating=star,
                comment=clean_comment,
                is_premium=is_prem,
                created_at=now_ist,
                updated_at=now_ist,
            )
        )
        if hasattr(user, "reviews"):
            user.reviews = int(getattr(user, "reviews", 0) or 0) + 1
        if hasattr(user, "points"):
            user.points = int(getattr(user, "points", 0) or 0) + 10
        

    db.commit()
    return {
        "message": "Book review saved! ⭐",
        "reward_points": 10 if is_first else 0,
        "updated": not is_first,
    }


@router.put("/api/admin/books/{book_id}/meta")
def update_book_meta(
    book_id: int, payload: BookMetaPayload, db: Session = Depends(get_db)
):
    book = db.query(models.BookFile).filter(models.BookFile.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    meta = db.query(BookMeta).filter(BookMeta.book_id == book_id).first()
    if not meta:
        meta = BookMeta(book_id=book_id)
        db.add(meta)

    if payload.author is not None:
        clean_author = payload.author.strip()[:160]
        meta.author = clean_author
        if hasattr(book, "author"):
            book.author = clean_author
    if payload.language is not None:
        meta.language = payload.language.strip()[:60]
    if payload.description is not None:
        clean_desc = payload.description.strip()[:2000]
        meta.description = clean_desc
        if hasattr(book, "description"):
            book.description = clean_desc
    meta.updated_at = _now_ist()
    db.commit()
    return {"message": "Book details updated ✅"}


@router.get("/api/admin/book-reviews")
def get_admin_book_reviews(
    admin_email: str = Query(default=""),
    db: Session = Depends(get_db),
):
    if admin_email and not _is_admin_email(admin_email, db):
        raise HTTPException(status_code=403, detail="Admin access required")
    rows = db.query(BookReview).order_by(BookReview.updated_at.desc()).all()
    books_map = {b.id: b.title for b in db.query(models.BookFile).all()}
    return [
        {
            "id": r.id,
            "book_id": r.book_id,
            "book_title": books_map.get(r.book_id, f"Book #{r.book_id}"),
            "user_email": r.user_email,
            "user_name": r.user_name or "Student",
            "rating": int(r.rating or 0),
            "comment": r.comment or "",
            "is_premium": bool(r.is_premium),
            "date": _format_ist_date(r.updated_at or r.created_at),
        }
        for r in rows
    ]