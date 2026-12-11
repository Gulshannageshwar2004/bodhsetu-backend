from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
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


class UserReview(models.Base):
    __tablename__ = "user_reviews"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String, unique=True, index=True, nullable=False)
    user_name = Column(String, nullable=False, default="BodhSetu Student")
    user_avatar = Column(Text, nullable=True)
    rating = Column(Integer, nullable=False)  # 1 to 5
    tags = Column(String, nullable=True, default="")
    feedback = Column(Text, nullable=True, default="")
    is_premium = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(IST).replace(tzinfo=None))
    updated_at = Column(DateTime, default=lambda: datetime.now(IST).replace(tzinfo=None))


try:
    UserReview.__table__.create(bind=engine, checkfirst=True)
except Exception as e:
    print("UserReview Table Sync Warning:", e)


class ReviewSubmitPayload(BaseModel):
    email: str
    rating: int
    feedback: Optional[str] = ""
    tags: Optional[str] = ""


def _user_is_premium(user) -> bool:
    if not user:
        return False
    if bool(getattr(user, "is_premium", False)):
        return True
    plan = str(getattr(user, "subscription_plan", "") or getattr(user, "plan", "") or "").lower()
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


@router.post("/api/reviews/submit")
def submit_review(payload: ReviewSubmitPayload, db: Session = Depends(get_db)):
    email = (payload.email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Login required to submit review")
    if payload.rating < 1 or payload.rating > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")

    user = db.query(models.User).filter(models.User.email == email).first()
    if not user:
        raise HTTPException(status_code=401, detail="Only registered logged-in users can submit a review")

    clean_feedback = (payload.feedback or "").strip()[:600]
    clean_tags = (payload.tags or "").strip()[:200]
    now_ist = datetime.now(IST).replace(tzinfo=None)
    user_name = getattr(user, "name", None) or email.split("@")[0]
    user_avatar = getattr(user, "profile_image", None)
    is_prem = _user_is_premium(user)

    existing = db.query(UserReview).filter(UserReview.user_email == email).first()
    is_first_review = existing is None

    if existing:
        existing.rating = payload.rating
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
                rating=payload.rating,
                tags=clean_tags,
                feedback=clean_feedback,
                is_premium=is_prem,
                created_at=now_ist,
                updated_at=now_ist,
            )
        )
        # First review par user ko +1 review count & +20 reward points
        if hasattr(user, "reviews"):
            user.reviews = int(getattr(user, "reviews", 0) or 0) + 1
        if hasattr(user, "points"):
            user.points = int(getattr(user, "points", 0) or 0) + 20

    db.commit()
    return {
        "message": "Thank you for your feedback! 🎉",
        "reward_points": 20 if is_first_review else 0,
        "updated": not is_first_review,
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
            "rating": row.rating,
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
    for r in rows:
        star = max(1, min(5, int(r.rating or 5)))
        rating_sum += star
        distribution[str(star)] += 1

    avg_rating = round(rating_sum / total, 1) if total > 0 else 0.0

    reviews_list = [
        {
            "id": r.id,
            "name": r.user_name or "Student",
            "avatar": r.user_avatar,
            "rating": int(r.rating),
            "tags": [t.strip() for t in (r.tags or "").split(",") if t.strip()],
            "feedback": r.feedback or "",
            "is_premium": bool(r.is_premium),
            "date": _format_ist_date(r.updated_at or r.created_at),
        }
        for r in rows[:limit]
    ]

    return {
        "average_rating": avg_rating,
        "total_reviews": total,
        "distribution": distribution,
        "reviews": reviews_list,
    }


@router.get("/api/user/live-summary")
def get_user_live_summary(email: str, db: Session = Depends(get_db)):
    clean_email = (email or "").strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail="Email required")

    user = db.query(models.User).filter(models.User.email == clean_email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    is_prem = _user_is_premium(user)
    now_ist = datetime.now(IST).replace(tzinfo=None)

    # Start & Expiry dates safely resolve karo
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
            expiry_dt = datetime.fromisoformat(expiry_dt.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            expiry_dt = None

    if is_prem and not expiry_dt:
        # Agar expiry column null hai toh start date se 365 din calculate karo
        base_start = start_dt if isinstance(start_dt, datetime) else now_ist
        expiry_dt = base_start + timedelta(days=365)

    days_remaining = 0
    validity_percent = 0
    if is_prem and isinstance(expiry_dt, datetime):
        delta_days = (expiry_dt - now_ist).days
        days_remaining = max(0, delta_days)
        validity_percent = max(0, min(100, round((days_remaining / 365) * 100)))

    # Purchased items / history breakdown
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

    # Reviews count from UserReview table
    my_review = db.query(UserReview).filter(UserReview.user_email == clean_email).first()
    reviews_count = max(int(getattr(user, "reviews", 0) or 0), 1 if my_review else 0)

    total_downloads = int(getattr(user, "downloads", 0) or 0)
    if total_downloads == 0 and len(purchased_items) > 0:
        total_downloads = len(purchased_items)

    points = int(getattr(user, "points", 0) or 0)
    if points == 0:
        points = (total_downloads * 10) + (reviews_count * 20)

    # Optional: latest verified Razorpay payment info from analytics_events (safe fallback)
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