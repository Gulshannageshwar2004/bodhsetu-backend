import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    or_,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import Base, engine, get_db

# ==============================================================================
# CONSTANTS & TIMEZONE HELPERS
# ==============================================================================
IST = timezone(timedelta(hours=5, minutes=30))
MIN_PAYOUT_THRESHOLD_INR = 500.0
CREATOR_REVENUE_SHARE = 0.70
UPI_SECURITY_HOLD_HOURS = 48
MAX_ARTICLE_JSON_BYTES = 250_000  # 250 KB safety cap per article AST
MAX_UNVERIFIED_PENDING_GUIDES = 3

RESERVED_HANDLES = {
    "admin",
    "administrator",
    "api",
    "auth",
    "bodhsetu",
    "creator",
    "creators",
    "dashboard",
    "login",
    "notes",
    "payment",
    "profile",
    "pyq",
    "root",
    "settings",
    "studio",
    "support",
    "topics",
}

ALLOWED_DEPARTMENTS = {
    "core-cs",
    "web-dev",
    "ai-data",
    "cloud-devops",
    "maths",
    "dsa-coding",
}

ALLOWED_DIFFICULTIES = {"Beginner", "Intermediate", "Advanced"}
ALLOWED_BANNER_COLORS = {"slate", "blue", "teal", "emerald", "amber", "indigo"}
ALLOWED_ARTICLE_STATUSES = {
    "draft",
    "pending_review",
    "published",
    "changes_requested",
    "rejected",
}

HANDLE_RE = re.compile(r"^[a-z0-9_]{3,28}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
UPI_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z]{2,64}$")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def today_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def current_month_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m")


# ==============================================================================
# ENCRYPTION & MASKING HELPERS (FERNET AES-256)
# ==============================================================================
def _get_fernet() -> Fernet:
    key = (os.getenv("PAYOUT_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise HTTPException(
            status_code=503,
            detail="Payout encryption is not configured on the server.",
        )
    try:
        return Fernet(key.encode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Server payout encryption key is invalid.",
        )


def encrypt_secret(value: str) -> str:
    return _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    try:
        return _get_fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, HTTPException):
        return None


def mask_upi(upi_id: str) -> str:
    if "@" not in upi_id:
        return "***"
    user_part, bank_part = upi_id.split("@", 1)
    prefix = user_part[:2] if len(user_part) >= 2 else user_part[:1]
    return f"{prefix}***@{bank_part}"


def mask_pan(pan: str) -> str:
    if len(pan) != 10:
        return "***"
    return f"{pan[:2]}***{pan[-4:]}"


def is_safe_http_url(url: Optional[str]) -> bool:
    if not url:
        return True
    trimmed = url.strip()
    return (
        len(trimmed) <= 500
        and not any(ch.isspace() for ch in trimmed)
        and (trimmed.startswith("https://") or trimmed.startswith("http://"))
    )


def slugify(text: str, max_len: int = 90) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return s[:max_len].strip("-") or "untitled-guide"


def sanitize_social_links(links: Optional[Dict[str, str]]) -> Dict[str, str]:
    if not isinstance(links, dict):
        return {}
    allowed_keys = {"github", "linkedin", "youtube", "instagram", "website"}
    cleaned: Dict[str, str] = {}
    for k, v in links.items():
        key = str(k).strip().lower()
        val = str(v or "").strip()
        if key in allowed_keys and val and is_safe_http_url(val):
            cleaned[key] = val
    return cleaned


def get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "0.0.0.0"


def build_viewer_hash(ip: str, user_agent: str, scope: str, date_str: str) -> str:
    salt = os.getenv("VIEW_HASH_SALT") or os.getenv("PAYOUT_ENCRYPTION_KEY") or "bodhsetu-salt"
    raw = f"{salt}|{ip}|{user_agent[:180]}|{scope}|{date_str}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_upi_in_security_hold(upi_updated_at: Optional[datetime]) -> tuple[bool, Optional[str]]:
    if not upi_updated_at:
        return False, None
    ts = upi_updated_at if upi_updated_at.tzinfo else upi_updated_at.replace(tzinfo=timezone.utc)
    hold_until = ts + timedelta(hours=UPI_SECURITY_HOLD_HOURS)
    if now_utc() < hold_until:
        return True, hold_until.isoformat()
    return False, None


# ==============================================================================
# SQLALCHEMY MODELS (8 CLEAN TABLES — ZERO ALTER TABLE NEEDED)
# ==============================================================================
class Creator(Base):
    __tablename__ = "creators"

    id = Column(Integer, primary_key=True, index=True)
    user_email = Column(String(255), unique=True, index=True, nullable=False)
    handle = Column(String(40), unique=True, index=True, nullable=False)
    display_name = Column(String(120), nullable=False)
    avatar_url = Column(String(500), nullable=True)
    banner_color = Column(String(30), default="slate", nullable=False)
    bio = Column(String(400), default="", nullable=False)
    college = Column(String(160), default="", nullable=False)
    expertise = Column(String(160), default="", nullable=False)
    social_links = Column(JSON, default=dict, nullable=False)
    status = Column(String(24), default="invited", nullable=False)  # invited | active | suspended
    is_verified = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class CreatorPayoutProfile(Base):
    __tablename__ = "creator_payout_profiles"

    id = Column(Integer, primary_key=True, index=True)
    creator_id = Column(Integer, ForeignKey("creators.id", ondelete="CASCADE"), unique=True, nullable=False)
    account_holder_name = Column(String(140), nullable=False)
    upi_id_encrypted = Column(Text, nullable=False)
    upi_masked = Column(String(120), nullable=False)
    pan_encrypted = Column(Text, nullable=True)
    pan_masked = Column(String(40), nullable=True)
    upi_updated_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class TopicArticle(Base):
    __tablename__ = "topic_articles"

    id = Column(Integer, primary_key=True, index=True)
    creator_id = Column(Integer, ForeignKey("creators.id", ondelete="CASCADE"), index=True, nullable=False)
    department_slug = Column(String(48), index=True, nullable=False)
    subject_slug = Column(String(120), index=True, nullable=False)
    subject_title = Column(String(140), nullable=False)
    unit_number = Column(Integer, default=1, nullable=False)
    title = Column(String(180), nullable=False)
    slug = Column(String(140), unique=True, index=True, nullable=False)
    summary = Column(String(360), default="", nullable=False)
    difficulty = Column(String(24), default="Beginner", nullable=False)
    reading_time_mins = Column(Integer, default=5, nullable=False)
    content_json = Column(JSON, nullable=False)
    status = Column(String(28), default="draft", index=True, nullable=False)
    # draft | pending_review | published | changes_requested | rejected
    review_note = Column(Text, default="", nullable=False)
    views_count = Column(Integer, default=0, nullable=False)
    helpful_count = Column(Integer, default=0, nullable=False)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class ArticleViewDaily(Base):
    __tablename__ = "article_views_daily"
    __table_args__ = (
        UniqueConstraint("article_id", "viewer_hash", "view_date", name="uq_article_viewer_day"),
    )

    id = Column(Integer, primary_key=True, index=True)
    article_id = Column(Integer, ForeignKey("topic_articles.id", ondelete="CASCADE"), index=True, nullable=False)
    viewer_hash = Column(String(64), nullable=False)
    view_date = Column(String(10), index=True, nullable=False)  # YYYY-MM-DD (IST)
    read_seconds = Column(Integer, default=15, nullable=False)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)


class CreatorProfileVisitDaily(Base):
    __tablename__ = "creator_profile_visits_daily"
    __table_args__ = (
        UniqueConstraint("creator_id", "visitor_hash", "visit_date", name="uq_creator_profile_visit_day"),
    )

    id = Column(Integer, primary_key=True, index=True)
    creator_id = Column(Integer, ForeignKey("creators.id", ondelete="CASCADE"), index=True, nullable=False)
    visitor_hash = Column(String(64), nullable=False)
    visit_date = Column(String(10), index=True, nullable=False)  # YYYY-MM-DD (IST)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)


class ArticleHelpfulVote(Base):
    __tablename__ = "article_helpful_votes"
    __table_args__ = (
        UniqueConstraint("article_id", "voter_hash", name="uq_article_helpful_voter"),
    )

    id = Column(Integer, primary_key=True, index=True)
    article_id = Column(Integer, ForeignKey("topic_articles.id", ondelete="CASCADE"), index=True, nullable=False)
    voter_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)


class MonthlyAdPool(Base):
    __tablename__ = "monthly_ad_pools"

    id = Column(Integer, primary_key=True, index=True)
    month_key = Column(String(7), unique=True, index=True, nullable=False)  # YYYY-MM
    total_adsense_inr = Column(Float, default=0.0, nullable=False)
    total_verified_views = Column(Integer, default=0, nullable=False)
    effective_rpm = Column(Float, default=0.0, nullable=False)
    status = Column(String(20), default="locked", nullable=False)  # open | locked
    notes = Column(String(300), default="", nullable=False)
    calculated_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)


class PayoutLedger(Base):
    __tablename__ = "payout_ledger"
    __table_args__ = (
        UniqueConstraint("creator_id", "month_key", name="uq_creator_month_payout"),
    )

    id = Column(Integer, primary_key=True, index=True)
    creator_id = Column(Integer, ForeignKey("creators.id", ondelete="CASCADE"), index=True, nullable=False)
    month_key = Column(String(7), index=True, nullable=False)  # YYYY-MM
    verified_views = Column(Integer, default=0, nullable=False)
    gross_earning_inr = Column(Float, default=0.0, nullable=False)
    creator_share_70_inr = Column(Float, default=0.0, nullable=False)
    status = Column(String(24), default="carry_forward", nullable=False)
    # carry_forward | ready_to_pay | hold_48h | paid
    utr_reference = Column(String(120), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=now_utc, nullable=False)


def init_creator_tables() -> None:
    """Safely create Creator Studio tables if they do not exist yet."""
    Base.metadata.create_all(bind=engine)


# ==============================================================================
# PYDANTIC REQUEST SCHEMAS
# ==============================================================================
class InviteCreatorRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    display_name: str = Field(..., min_length=2, max_length=120)
    handle: Optional[str] = Field(None, max_length=28)
    is_verified: bool = True


class OnboardCreatorRequest(BaseModel):
    display_name: str = Field(..., min_length=2, max_length=120)
    handle: Optional[str] = Field(None, max_length=28)
    college: str = Field("", max_length=160)
    expertise: str = Field("", max_length=160)
    bio: str = Field("", max_length=400)


class UpdateCreatorProfileRequest(BaseModel):
    display_name: str = Field(..., min_length=2, max_length=120)
    handle: str = Field(..., min_length=3, max_length=28)
    bio: str = Field("", max_length=400)
    college: str = Field("", max_length=160)
    expertise: str = Field("", max_length=160)
    avatar_url: Optional[str] = Field(None, max_length=500)
    banner_color: str = Field("slate", max_length=30)
    social_links: Optional[Dict[str, str]] = None


class SavePayoutProfileRequest(BaseModel):
    account_holder_name: str = Field(..., min_length=2, max_length=140)
    upi_id: str = Field(..., min_length=5, max_length=120)
    pan_number: Optional[str] = Field(None, max_length=12)


class SaveArticleRequest(BaseModel):
    department_slug: str = Field(..., min_length=2, max_length=48)
    subject_slug: str = Field(..., min_length=2, max_length=120)
    subject_title: str = Field(..., min_length=2, max_length=140)
    unit_number: int = Field(1, ge=1, le=12)
    title: str = Field(..., min_length=5, max_length=180)
    slug: Optional[str] = Field(None, max_length=140)
    summary: str = Field("", max_length=360)
    difficulty: str = Field("Beginner", max_length=24)
    reading_time_mins: int = Field(5, ge=1, le=90)
    content_json: Dict[str, Any]
    submit_for_review: bool = False


class AdminUpdateArticleRequest(BaseModel):
    department_slug: str = Field(..., min_length=2, max_length=48)
    subject_slug: str = Field(..., min_length=2, max_length=120)
    subject_title: str = Field(..., min_length=2, max_length=140)
    unit_number: int = Field(1, ge=1, le=12)
    title: str = Field(..., min_length=5, max_length=180)
    summary: str = Field("", max_length=360)
    difficulty: str = Field("Beginner", max_length=24)
    reading_time_mins: int = Field(5, ge=1, le=90)
    content_json: Dict[str, Any]
    status: Optional[str] = Field(None, max_length=28)
    review_note: Optional[str] = Field(None, max_length=600)


class AdminArticleStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(draft|pending_review|published|changes_requested|rejected)$")
    review_note: str = Field("", max_length=600)


class AdminManageCreatorRequest(BaseModel):
    is_verified: Optional[bool] = None
    status: Optional[str] = Field(None, pattern="^(active|suspended)$")


class ReviewDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(approve|changes_requested|reject)$")
    review_note: str = Field("", max_length=600)


class RecordViewRequest(BaseModel):
    read_seconds: int = Field(..., ge=0, le=3600)
    scroll_depth: int = Field(0, ge=0, le=100)


class CalculateAdPoolRequest(BaseModel):
    month_key: str = Field(..., description="YYYY-MM")
    total_adsense_inr: float = Field(..., ge=0, le=10_000_000)
    notes: str = Field("", max_length=300)


class MarkPayoutPaidRequest(BaseModel):
    utr_reference: str = Field(..., min_length=6, max_length=120)


# ==============================================================================
# SERIALIZERS & SHARED HELPERS (STRICT PUBLIC VS PRIVATE SEPARATION)
# ==============================================================================
def serialize_public_creator(creator: Creator) -> Dict[str, Any]:
    """Never expose email, UPI, PAN, or earnings on public endpoints."""
    return {
        "handle": creator.handle,
        "display_name": creator.display_name,
        "avatar_url": creator.avatar_url,
        "banner_color": creator.banner_color,
        "bio": creator.bio,
        "college": creator.college,
        "expertise": creator.expertise,
        "social_links": creator.social_links or {},
        "is_verified": bool(creator.is_verified),
        "joined_at": creator.created_at.strftime("%b %Y") if creator.created_at else "",
    }


def serialize_article_card(article: TopicArticle, creator: Optional[Creator] = None) -> Dict[str, Any]:
    return {
        "id": article.id,
        "title": article.title,
        "slug": article.slug,
        "summary": article.summary,
        "department_slug": article.department_slug,
        "subject_slug": article.subject_slug,
        "subject_title": article.subject_title,
        "unit_number": article.unit_number,
        "difficulty": article.difficulty,
        "reading_time_mins": article.reading_time_mins,
        "status": article.status,
        "review_note": article.review_note if article.status != "published" else "",
        "views_count": article.views_count,
        "helpful_count": article.helpful_count,
        "published_at": article.published_at.isoformat() if article.published_at else None,
        "updated_at": article.updated_at.isoformat() if article.updated_at else None,
        "author": serialize_public_creator(creator) if creator else None,
    }


def _validate_content_json(content_json: Dict[str, Any]) -> None:
    if not isinstance(content_json, dict) or content_json.get("type") != "doc":
        raise HTTPException(
            status_code=400,
            detail="Article content must be a valid Tiptap document JSON.",
        )
    encoded_size = len(json.dumps(content_json, ensure_ascii=False).encode("utf-8"))
    if encoded_size > MAX_ARTICLE_JSON_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Article content exceeds maximum allowed size (250 KB).",
        )


def _generate_unique_handle(db: Session, base_name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", base_name.strip().lower()).strip("_")
    cleaned = cleaned[:20] if len(cleaned) >= 3 else f"educator_{cleaned or 'user'}"
    if cleaned in RESERVED_HANDLES:
        cleaned = f"{cleaned}_edu"

    candidate = cleaned
    suffix = 1
    while db.query(Creator).filter(Creator.handle == candidate).first():
        candidate = f"{cleaned[:22]}_{suffix}"
        suffix += 1
    return candidate


def _get_creator_profile_visits(
    db: Session,
    creator_id: int,
    since_date: Optional[str] = None,
) -> int:
    q = db.query(func.count(CreatorProfileVisitDaily.id)).filter(
        CreatorProfileVisitDaily.creator_id == creator_id
    )
    if since_date:
        q = q.filter(CreatorProfileVisitDaily.visit_date >= since_date)
    return int(q.scalar() or 0)


# ==============================================================================
# ROUTER FACTORY (ZERO CIRCULAR IMPORTS WITH main.py)
# ==============================================================================
def create_creators_router(
    get_verified_email: Callable[[Request], Optional[str]],
    admin_email: str,
    get_staff_admin_email: Optional[Callable[[Request], Optional[str]]] = None,
) -> APIRouter:
    router = APIRouter(tags=["BodhSetu Creators & Monetization"])
    normalized_admin_email = (admin_email or "").strip().lower()

    def require_email(request: Request) -> str:
        email = get_verified_email(request)
        if not email:
            raise HTTPException(status_code=401, detail="Authentication required.")
        return email.strip().lower()

    def require_admin(request: Request) -> str:
        # 1. Dedicated Super Admin token from Admin Console (blocks pyq_uploader & students)
        if get_staff_admin_email is not None:
            staff_email = get_staff_admin_email(request)
            if staff_email:
                return staff_email.strip().lower()

        # 2. Fallback: Google OAuth Admin token from Creator Studio
        email = require_email(request)
        if not normalized_admin_email or email != normalized_admin_email:
            raise HTTPException(status_code=403, detail="Admin access required.")
        return email

    def require_creator(
        request: Request,
        db: Session = Depends(get_db),
    ) -> Creator:
        email = require_email(request)
        creator = (
            db.query(Creator)
            .filter(func.lower(Creator.user_email) == email)
            .first()
        )
        if not creator:
            raise HTTPException(
                status_code=403,
                detail="Creator profile not found. Complete creator onboarding first.",
            )
        if creator.status == "suspended":
            raise HTTPException(
                status_code=403,
                detail="Your creator account is suspended.",
            )
        if creator.status not in {"invited", "active"}:
            raise HTTPException(
                status_code=403,
                detail="Creator account is not active.",
            )
        return creator

    def enforce_pending_queue_limit(db: Session, creator: Creator, exclude_article_id: Optional[int] = None) -> None:
        if creator.is_verified or creator.user_email.lower() == normalized_admin_email:
            return
        q = db.query(func.count(TopicArticle.id)).filter(
            TopicArticle.creator_id == creator.id,
            TopicArticle.status == "pending_review",
        )
        if exclude_article_id is not None:
            q = q.filter(TopicArticle.id != exclude_article_id)
        pending_count = int(q.scalar() or 0)
        if pending_count >= MAX_UNVERIFIED_PENDING_GUIDES:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"You already have {MAX_UNVERIFIED_PENDING_GUIDES} guides pending review. "
                    "Wait for editorial approval before submitting more."
                ),
            )

    # --------------------------------------------------------------------------
    # 1. PUBLIC CREATOR PROFILE, VISITS & PUBLISHED ARTICLES (NO AUTH REQUIRED)
    # --------------------------------------------------------------------------
    @router.get("/api/creators/public/{handle}")
    def get_public_creator_profile(handle: str, db: Session = Depends(get_db)):
        clean_handle = handle.strip().lower().lstrip("@")
        if not HANDLE_RE.match(clean_handle):
            raise HTTPException(status_code=404, detail="Creator not found.")

        creator = (
            db.query(Creator)
            .filter(Creator.handle == clean_handle, Creator.status != "suspended")
            .first()
        )
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        articles = (
            db.query(TopicArticle)
            .filter(
                TopicArticle.creator_id == creator.id,
                TopicArticle.status == "published",
            )
            .order_by(TopicArticle.published_at.desc())
            .all()
        )

        total_reads = sum(a.views_count for a in articles)
        total_helpful = sum(a.helpful_count for a in articles)
        profile_visits = _get_creator_profile_visits(db, creator.id)

        return {
            "creator": serialize_public_creator(creator),
            "stats": {
                "published_guides": len(articles),
                "total_reads": total_reads,
                "total_helpful": total_helpful,
                "profile_visits": profile_visits,
            },
            "articles": [serialize_article_card(a) for a in articles],
        }

    @router.post("/api/creators/public/{handle}/visit")
    def record_creator_profile_visit(
        handle: str,
        request: Request,
        db: Session = Depends(get_db),
    ):
        clean_handle = handle.strip().lower().lstrip("@")
        if not HANDLE_RE.match(clean_handle):
            raise HTTPException(status_code=404, detail="Creator not found.")

        creator = (
            db.query(Creator)
            .filter(Creator.handle == clean_handle, Creator.status != "suspended")
            .first()
        )
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        # Exclude creator's own profile visits
        viewer_email = get_verified_email(request)
        if viewer_email and creator.user_email.lower() == viewer_email.strip().lower():
            return {
                "counted": False,
                "reason": "self_visit",
                "profile_visits": _get_creator_profile_visits(db, creator.id),
            }

        today = today_ist_str()
        visitor_hash = build_viewer_hash(
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            scope=f"creator_profile:{creator.id}",
            date_str=today,
        )

        try:
            db.add(
                CreatorProfileVisitDaily(
                    creator_id=creator.id,
                    visitor_hash=visitor_hash,
                    visit_date=today,
                )
            )
            db.commit()
            return {
                "counted": True,
                "profile_visits": _get_creator_profile_visits(db, creator.id),
            }
        except IntegrityError:
            db.rollback()
            return {
                "counted": False,
                "reason": "already_counted_today",
                "profile_visits": _get_creator_profile_visits(db, creator.id),
            }

    @router.get("/api/topics/articles")
    def list_published_articles(
        department: Optional[str] = Query(None),
        subject: Optional[str] = Query(None),
        q: Optional[str] = Query(None, max_length=100),
        limit: int = Query(50, ge=1, le=100),
        db: Session = Depends(get_db),
    ):
        query = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
            .filter(TopicArticle.status == "published", Creator.status != "suspended")
        )
        if department:
            query = query.filter(TopicArticle.department_slug == department.strip().lower())
        if subject:
            query = query.filter(TopicArticle.subject_slug == subject.strip().lower())
        if q and q.strip():
            pattern = f"%{q.strip()}%"
            query = query.filter(
                or_(
                    TopicArticle.title.ilike(pattern),
                    TopicArticle.subject_title.ilike(pattern),
                    TopicArticle.summary.ilike(pattern),
                )
            )

        rows = (
            query.order_by(TopicArticle.published_at.desc(), TopicArticle.unit_number.asc())
            .limit(limit)
            .all()
        )
        return {
            "articles": [serialize_article_card(article, creator) for article, creator in rows]
        }

    @router.get("/api/topics/articles/{slug}")
    def get_published_article_detail(slug: str, db: Session = Depends(get_db)):
        clean_slug = slug.strip().lower()
        if not SLUG_RE.match(clean_slug):
            raise HTTPException(status_code=404, detail="Guide not found.")

        row = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
            .filter(TopicArticle.slug == clean_slug, TopicArticle.status == "published")
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Guide not found.")

        article, creator = row
        payload = serialize_article_card(article, creator)
        payload["content_json"] = article.content_json
        return payload

    # --------------------------------------------------------------------------
    # 2. ANTI-FRAUD VERIFIED VIEW & HELPFUL VOTE ENDPOINTS
    # --------------------------------------------------------------------------
    @router.post("/api/topics/articles/{slug}/view")
    def record_verified_article_view(
        slug: str,
        body: RecordViewRequest,
        request: Request,
        db: Session = Depends(get_db),
    ):
        if body.read_seconds < 15 or body.scroll_depth < 25:
            return {"counted": False, "reason": "insufficient_engagement"}

        article = (
            db.query(TopicArticle)
            .filter(
                TopicArticle.slug == slug.strip().lower(),
                TopicArticle.status == "published",
            )
            .first()
        )
        if not article:
            raise HTTPException(status_code=404, detail="Guide not found.")

        # Block author self-views from inflating revenue share
        viewer_email = get_verified_email(request)
        if viewer_email:
            author = db.query(Creator).filter(Creator.id == article.creator_id).first()
            if author and author.user_email.lower() == viewer_email.strip().lower():
                return {"counted": False, "reason": "author_self_view"}

        today = today_ist_str()
        viewer_hash = build_viewer_hash(
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            scope=f"article:{article.id}",
            date_str=today,
        )

        try:
            view_row = ArticleViewDaily(
                article_id=article.id,
                viewer_hash=viewer_hash,
                view_date=today,
                read_seconds=min(body.read_seconds, 1800),
            )
            db.add(view_row)
            article.views_count = (article.views_count or 0) + 1
            db.commit()
            return {"counted": True, "views_count": article.views_count}
        except IntegrityError:
            db.rollback()
            return {
                "counted": False,
                "reason": "already_counted_today",
                "views_count": article.views_count,
            }

    @router.post("/api/topics/articles/{slug}/helpful")
    def toggle_article_helpful(
        slug: str,
        request: Request,
        db: Session = Depends(get_db),
    ):
        article = (
            db.query(TopicArticle)
            .filter(
                TopicArticle.slug == slug.strip().lower(),
                TopicArticle.status == "published",
            )
            .first()
        )
        if not article:
            raise HTTPException(status_code=404, detail="Guide not found.")

        viewer_email = get_verified_email(request)
        identity = (
            f"email:{viewer_email.strip().lower()}"
            if viewer_email
            else f"anon:{get_client_ip(request)}|{request.headers.get('user-agent', '')[:120]}"
        )
        voter_hash = hashlib.sha256(f"{article.id}|{identity}".encode("utf-8")).hexdigest()

        existing = (
            db.query(ArticleHelpfulVote)
            .filter(
                ArticleHelpfulVote.article_id == article.id,
                ArticleHelpfulVote.voter_hash == voter_hash,
            )
            .first()
        )
        if existing:
            db.delete(existing)
            article.helpful_count = max(0, (article.helpful_count or 0) - 1)
            db.commit()
            return {"voted": False, "helpful_count": article.helpful_count}

        try:
            db.add(ArticleHelpfulVote(article_id=article.id, voter_hash=voter_hash))
            article.helpful_count = (article.helpful_count or 0) + 1
            db.commit()
            return {"voted": True, "helpful_count": article.helpful_count}
        except IntegrityError:
            db.rollback()
            db.refresh(article)
            return {"voted": True, "helpful_count": article.helpful_count}

    # --------------------------------------------------------------------------
    # 3. SELF-ONBOARDING, PROFILE SUMMARY & CREATOR STUDIO WORKSPACE
    # --------------------------------------------------------------------------
    @router.post("/api/creator/onboard")
    def onboard_self_as_creator(
        body: OnboardCreatorRequest,
        request: Request,
        db: Session = Depends(get_db),
    ):
        email = require_email(request)
        existing = (
            db.query(Creator)
            .filter(func.lower(Creator.user_email) == email)
            .first()
        )
        if existing:
            if existing.status == "suspended":
                raise HTTPException(
                    status_code=403,
                    detail="Your creator account is suspended.",
                )
            return {
                "message": "Creator profile already active.",
                "creator": serialize_public_creator(existing),
            }

        if body.handle and body.handle.strip():
            clean_handle = body.handle.strip().lower().lstrip("@")
            if not HANDLE_RE.match(clean_handle) or clean_handle in RESERVED_HANDLES:
                raise HTTPException(
                    status_code=400,
                    detail="Handle must be 3–28 lowercase letters, numbers, or underscores.",
                )
            if db.query(Creator).filter(Creator.handle == clean_handle).first():
                raise HTTPException(status_code=409, detail="This handle is already taken.")
        else:
            clean_handle = _generate_unique_handle(db, body.display_name)

        creator = Creator(
            user_email=email,
            handle=clean_handle,
            display_name=body.display_name.strip(),
            college=body.college.strip(),
            expertise=body.expertise.strip(),
            bio=body.bio.strip(),
            status="active",
            is_verified=(email == normalized_admin_email),
        )
        try:
            db.add(creator)
            db.commit()
            db.refresh(creator)
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Creator profile or handle already exists. Please retry.",
            )
        return {
            "message": f"Welcome @{creator.handle}! Your Creator Studio is ready.",
            "creator": serialize_public_creator(creator),
        }

    @router.get("/api/creator/me/summary")
    def get_my_creator_summary(
        request: Request,
        db: Session = Depends(get_db),
    ):
        """Lightweight summary for bodhsetu.in/profile (never throws 403 for students)."""
        email = require_email(request)
        is_admin = bool(normalized_admin_email and email == normalized_admin_email)
        creator = (
            db.query(Creator)
            .filter(func.lower(Creator.user_email) == email)
            .first()
        )
        if not creator:
            return {
                "is_creator": False,
                "is_admin": is_admin,
                "creator": None,
                "stats": None,
            }

        articles = (
            db.query(TopicArticle)
            .filter(TopicArticle.creator_id == creator.id)
            .all()
        )
        cutoff_28d = (datetime.now(IST) - timedelta(days=28)).strftime("%Y-%m-%d")
        article_ids = [a.id for a in articles]
        views_28d = 0
        if article_ids:
            views_28d = int(
                db.query(func.count(ArticleViewDaily.id))
                .filter(
                    ArticleViewDaily.article_id.in_(article_ids),
                    ArticleViewDaily.view_date >= cutoff_28d,
                )
                .scalar()
                or 0
            )

        profile_visits = _get_creator_profile_visits(db, creator.id)
        pending_balance_inr = round(
            float(
                db.query(func.coalesce(func.sum(PayoutLedger.creator_share_70_inr), 0.0))
                .filter(
                    PayoutLedger.creator_id == creator.id,
                    PayoutLedger.status != "paid",
                )
                .scalar()
                or 0.0
            ),
            2,
        )

        return {
            "is_creator": creator.status != "suspended",
            "is_admin": is_admin,
            "creator": {
                **serialize_public_creator(creator),
                "status": creator.status,
            },
            "stats": {
                "total_guides": len(articles),
                "published_guides": sum(1 for a in articles if a.status == "published"),
                "pending_review": sum(1 for a in articles if a.status == "pending_review"),
                "total_reads": sum(a.views_count for a in articles),
                "views_last_28_days": views_28d,
                "profile_visits": profile_visits,
                "total_helpful": sum(a.helpful_count for a in articles),
                "pending_balance_inr": pending_balance_inr,
            },
        }

    @router.get("/api/creator/studio/overview")
    def get_creator_studio_overview(
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        if creator.status == "invited":
            creator.status = "active"
            db.commit()

        articles = (
            db.query(TopicArticle)
            .filter(TopicArticle.creator_id == creator.id)
            .order_by(TopicArticle.updated_at.desc())
            .all()
        )

        cutoff_28d = (datetime.now(IST) - timedelta(days=28)).strftime("%Y-%m-%d")
        article_ids = [a.id for a in articles]
        views_28d = 0
        current_month_views = 0
        month_prefix = f"{current_month_ist_str()}%"

        if article_ids:
            views_28d = (
                db.query(func.count(ArticleViewDaily.id))
                .filter(
                    ArticleViewDaily.article_id.in_(article_ids),
                    ArticleViewDaily.view_date >= cutoff_28d,
                )
                .scalar()
                or 0
            )
            current_month_views = (
                db.query(func.count(ArticleViewDaily.id))
                .filter(
                    ArticleViewDaily.article_id.in_(article_ids),
                    ArticleViewDaily.view_date.like(month_prefix),
                )
                .scalar()
                or 0
            )

        profile_visits_total = _get_creator_profile_visits(db, creator.id)
        profile_visits_28d = _get_creator_profile_visits(db, creator.id, since_date=cutoff_28d)

        payout_profile = (
            db.query(CreatorPayoutProfile)
            .filter(CreatorPayoutProfile.creator_id == creator.id)
            .first()
        )
        in_hold, hold_until = (
            is_upi_in_security_hold(payout_profile.upi_updated_at)
            if payout_profile
            else (False, None)
        )

        ledgers = (
            db.query(PayoutLedger)
            .filter(PayoutLedger.creator_id == creator.id)
            .order_by(PayoutLedger.month_key.desc())
            .all()
        )

        total_paid_inr = round(
            sum(l.creator_share_70_inr for l in ledgers if l.status == "paid"), 2
        )
        pending_balance_inr = round(
            sum(l.creator_share_70_inr for l in ledgers if l.status != "paid"), 2
        )

        return {
            "creator": {
                **serialize_public_creator(creator),
                "email": creator.user_email,
                "status": creator.status,
            },
            "analytics": {
                "total_guides": len(articles),
                "published_guides": sum(1 for a in articles if a.status == "published"),
                "pending_review": sum(1 for a in articles if a.status == "pending_review"),
                "total_verified_reads": sum(a.views_count for a in articles),
                "views_last_28_days": int(views_28d),
                "views_current_month": int(current_month_views),
                "profile_visits": profile_visits_total,
                "profile_visits_28d": profile_visits_28d,
                "total_helpful": sum(a.helpful_count for a in articles),
            },
            "monetization": {
                "revenue_share_percent": 70,
                "min_payout_threshold_inr": MIN_PAYOUT_THRESHOLD_INR,
                "pending_balance_inr": pending_balance_inr,
                "total_paid_inr": total_paid_inr,
                "payout_profile": {
                    "configured": payout_profile is not None,
                    "account_holder_name": payout_profile.account_holder_name if payout_profile else "",
                    "upi_masked": payout_profile.upi_masked if payout_profile else "",
                    "pan_masked": payout_profile.pan_masked if payout_profile else "",
                    "in_48h_security_hold": in_hold,
                    "hold_until": hold_until,
                },
                "payout_history": [
                    {
                        "id": l.id,
                        "month_key": l.month_key,
                        "verified_views": l.verified_views,
                        "creator_share_70_inr": l.creator_share_70_inr,
                        "status": l.status,
                        "utr_reference": l.utr_reference,
                        "paid_at": l.paid_at.isoformat() if l.paid_at else None,
                    }
                    for l in ledgers
                ],
            },
            "articles": [serialize_article_card(a) for a in articles],
        }

    @router.put("/api/creator/profile")
    def update_creator_profile(
        body: UpdateCreatorProfileRequest,
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        clean_handle = body.handle.strip().lower().lstrip("@")
        if not HANDLE_RE.match(clean_handle) or clean_handle in RESERVED_HANDLES:
            raise HTTPException(
                status_code=400,
                detail="Handle must be 3–28 lowercase letters, numbers, or underscores.",
            )

        if clean_handle != creator.handle:
            exists = (
                db.query(Creator)
                .filter(Creator.handle == clean_handle, Creator.id != creator.id)
                .first()
            )
            if exists:
                raise HTTPException(status_code=409, detail="This handle is already taken.")
            creator.handle = clean_handle

        if body.avatar_url and not is_safe_http_url(body.avatar_url):
            raise HTTPException(status_code=400, detail="Invalid avatar URL.")

        creator.display_name = body.display_name.strip()
        creator.bio = body.bio.strip()
        creator.college = body.college.strip()
        creator.expertise = body.expertise.strip()
        if body.avatar_url is not None:
            creator.avatar_url = body.avatar_url.strip() or None
        creator.banner_color = (
            body.banner_color.strip().lower()
            if body.banner_color.strip().lower() in ALLOWED_BANNER_COLORS
            else "slate"
        )
        creator.social_links = sanitize_social_links(body.social_links)
        creator.status = "active"

        try:
            db.commit()
            db.refresh(creator)
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="This handle is already taken.")
        return {"message": "Profile updated.", "creator": serialize_public_creator(creator)}

    @router.put("/api/creator/payout-profile")
    def save_creator_payout_profile(
        body: SavePayoutProfileRequest,
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        upi_clean = body.upi_id.strip().lower()
        if not UPI_RE.match(upi_clean):
            raise HTTPException(
                status_code=400,
                detail="Enter a valid UPI ID (for example: name@okaxis or 98xxxxxx@ybl).",
            )

        pan_encrypted = None
        pan_masked = None
        if body.pan_number and body.pan_number.strip():
            pan_clean = body.pan_number.strip().upper()
            if not PAN_RE.match(pan_clean):
                raise HTTPException(status_code=400, detail="Invalid PAN format.")
            pan_encrypted = encrypt_secret(pan_clean)
            pan_masked = mask_pan(pan_clean)

        upi_encrypted = encrypt_secret(upi_clean)
        upi_masked = mask_upi(upi_clean)
        now = now_utc()

        profile = (
            db.query(CreatorPayoutProfile)
            .filter(CreatorPayoutProfile.creator_id == creator.id)
            .first()
        )
        if profile:
            profile.account_holder_name = body.account_holder_name.strip()
            profile.upi_id_encrypted = upi_encrypted
            profile.upi_masked = upi_masked
            if pan_encrypted:
                profile.pan_encrypted = pan_encrypted
                profile.pan_masked = pan_masked
            profile.upi_updated_at = now
        else:
            profile = CreatorPayoutProfile(
                creator_id=creator.id,
                account_holder_name=body.account_holder_name.strip(),
                upi_id_encrypted=upi_encrypted,
                upi_masked=upi_masked,
                pan_encrypted=pan_encrypted,
                pan_masked=pan_masked,
                upi_updated_at=now,
            )
            db.add(profile)

        db.commit()
        _, hold_until = is_upi_in_security_hold(now)
        return {
            "message": "Encrypted UPI details saved. A 48-hour payout security hold applies to new UPI changes.",
            "upi_masked": upi_masked,
            "pan_masked": profile.pan_masked or "",
            "hold_until": hold_until,
        }

    # --------------------------------------------------------------------------
    # 4. CREATOR ARTICLE DRAFT / EDIT / SUBMIT FOR REVIEW
    # --------------------------------------------------------------------------
    @router.get("/api/creator/articles/{article_id}")
    def get_creator_own_article(
        article_id: int,
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        article = (
            db.query(TopicArticle)
            .filter(TopicArticle.id == article_id, TopicArticle.creator_id == creator.id)
            .first()
        )
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")
        payload = serialize_article_card(article, creator)
        payload["content_json"] = article.content_json
        return payload

    @router.post("/api/creator/articles")
    def create_creator_article(
        body: SaveArticleRequest,
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        _validate_content_json(body.content_json)
        if body.submit_for_review:
            enforce_pending_queue_limit(db, creator)

        dept = body.department_slug.strip().lower()
        if dept not in ALLOWED_DEPARTMENTS:
            raise HTTPException(status_code=400, detail="Invalid department track.")

        difficulty = body.difficulty.strip()
        if difficulty not in ALLOWED_DIFFICULTIES:
            difficulty = "Beginner"

        base_slug = slugify(body.slug or body.title)
        candidate = base_slug
        n = 1
        while db.query(TopicArticle).filter(TopicArticle.slug == candidate).first():
            candidate = f"{base_slug[:120]}-{n}"
            n += 1

        article = TopicArticle(
            creator_id=creator.id,
            department_slug=dept,
            subject_slug=slugify(body.subject_slug, max_len=100),
            subject_title=body.subject_title.strip(),
            unit_number=body.unit_number,
            title=body.title.strip(),
            slug=candidate,
            summary=body.summary.strip(),
            difficulty=difficulty,
            reading_time_mins=body.reading_time_mins,
            content_json=body.content_json,
            status="pending_review" if body.submit_for_review else "draft",
        )
        db.add(article)
        db.commit()
        db.refresh(article)
        return {
            "message": "Submitted for editorial review." if body.submit_for_review else "Draft saved.",
            "article": serialize_article_card(article, creator),
        }

    @router.put("/api/creator/articles/{article_id}")
    def update_creator_article(
        article_id: int,
        body: SaveArticleRequest,
        creator: Creator = Depends(require_creator),
        db: Session = Depends(get_db),
    ):
        _validate_content_json(body.content_json)

        article = (
            db.query(TopicArticle)
            .filter(TopicArticle.id == article_id, TopicArticle.creator_id == creator.id)
            .first()
        )
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")

        if body.submit_for_review:
            enforce_pending_queue_limit(db, creator, exclude_article_id=article.id)

        dept = body.department_slug.strip().lower()
        if dept not in ALLOWED_DEPARTMENTS:
            raise HTTPException(status_code=400, detail="Invalid department track.")

        article.department_slug = dept
        article.subject_slug = slugify(body.subject_slug, max_len=100)
        article.subject_title = body.subject_title.strip()
        article.unit_number = body.unit_number
        article.title = body.title.strip()
        article.summary = body.summary.strip()
        article.difficulty = (
            body.difficulty.strip() if body.difficulty.strip() in ALLOWED_DIFFICULTIES else "Beginner"
        )
        article.reading_time_mins = body.reading_time_mins
        article.content_json = body.content_json

        # Any creator edit goes through editorial review before publishing
        article.status = "pending_review" if body.submit_for_review else "draft"
        if body.submit_for_review:
            article.review_note = ""

        db.commit()
        db.refresh(article)
        return {
            "message": "Submitted for editorial review." if body.submit_for_review else "Draft updated.",
            "article": serialize_article_card(article, creator),
        }

    # --------------------------------------------------------------------------
    # 5. ADMIN PANEL: FULL EDITORIAL CONTROL, CREATORS, 70% POOL & PAYOUTS
    # --------------------------------------------------------------------------
    @router.post("/api/admin/creators/invite")
    def admin_invite_creator(
        body: InviteCreatorRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        email = body.email.strip().lower()
        existing = db.query(Creator).filter(func.lower(Creator.user_email) == email).first()
        if existing:
            existing.status = "active" if existing.status == "suspended" else existing.status
            existing.is_verified = body.is_verified
            db.commit()
            return {
                "message": "Creator already enrolled (status verified).",
                "creator": serialize_public_creator(existing),
            }

        if body.handle:
            clean_handle = body.handle.strip().lower().lstrip("@")
            if not HANDLE_RE.match(clean_handle) or clean_handle in RESERVED_HANDLES:
                raise HTTPException(status_code=400, detail="Invalid creator handle.")
            if db.query(Creator).filter(Creator.handle == clean_handle).first():
                raise HTTPException(status_code=409, detail="Handle already exists.")
        else:
            clean_handle = _generate_unique_handle(db, body.display_name)

        creator = Creator(
            user_email=email,
            handle=clean_handle,
            display_name=body.display_name.strip(),
            status="invited",
            is_verified=body.is_verified,
        )
        db.add(creator)
        db.commit()
        db.refresh(creator)
        return {
            "message": f"Invited {email} as @{creator.handle}.",
            "creator": serialize_public_creator(creator),
        }

    @router.post("/api/admin/creators/{creator_id}/manage")
    def admin_manage_creator(
        creator_id: int,
        body: AdminManageCreatorRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        creator = db.query(Creator).filter(Creator.id == creator_id).first()
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        if body.is_verified is not None:
            creator.is_verified = body.is_verified
        if body.status is not None:
            creator.status = body.status

        db.commit()
        db.refresh(creator)
        return {
            "message": f"Updated @{creator.handle}.",
            "creator": {
                **serialize_public_creator(creator),
                "status": creator.status,
            },
        }

    @router.get("/api/admin/creators/list")
    def admin_list_creators(
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        creators = db.query(Creator).order_by(Creator.created_at.desc()).all()
        results = []
        for c in creators:
            payout = (
                db.query(CreatorPayoutProfile)
                .filter(CreatorPayoutProfile.creator_id == c.id)
                .first()
            )
            in_hold, hold_until = (
                is_upi_in_security_hold(payout.upi_updated_at) if payout else (False, None)
            )
            results.append(
                {
                    "id": c.id,
                    "email": c.user_email,
                    "handle": c.handle,
                    "display_name": c.display_name,
                    "status": c.status,
                    "is_verified": c.is_verified,
                    "profile_visits": _get_creator_profile_visits(db, c.id),
                    "upi_configured": payout is not None,
                    "upi_masked": payout.upi_masked if payout else "",
                    "in_48h_hold": in_hold,
                    "hold_until": hold_until,
                }
            )
        return {"creators": results}

    @router.get("/api/admin/articles/review-queue")
    def admin_get_review_queue(
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        rows = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
            .filter(TopicArticle.status == "pending_review")
            .order_by(TopicArticle.updated_at.asc())
            .all()
        )
        items = []
        for article, creator in rows:
            item = serialize_article_card(article, creator)
            item["content_json"] = article.content_json
            items.append(item)
        return {"queue": items}

    @router.get("/api/admin/articles/all")
    def admin_list_all_articles(
        status: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=200),
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        q = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
        )
        if status and status.strip().lower() in ALLOWED_ARTICLE_STATUSES:
            q = q.filter(TopicArticle.status == status.strip().lower())

        rows = q.order_by(TopicArticle.updated_at.desc()).limit(limit).all()
        return {
            "articles": [serialize_article_card(article, creator) for article, creator in rows]
        }

    @router.get("/api/admin/articles/{article_id}")
    def admin_get_article_detail(
        article_id: int,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        row = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
            .filter(TopicArticle.id == article_id)
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Article not found.")
        article, creator = row
        payload = serialize_article_card(article, creator)
        payload["content_json"] = article.content_json
        return payload

    @router.put("/api/admin/articles/{article_id}")
    def admin_update_any_article(
        article_id: int,
        body: AdminUpdateArticleRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        """Allows Admin to edit/improve any student guide while preserving author credit."""
        _validate_content_json(body.content_json)

        row = (
            db.query(TopicArticle, Creator)
            .join(Creator, Creator.id == TopicArticle.creator_id)
            .filter(TopicArticle.id == article_id)
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Article not found.")
        article, creator = row

        dept = body.department_slug.strip().lower()
        if dept not in ALLOWED_DEPARTMENTS:
            raise HTTPException(status_code=400, detail="Invalid department track.")

        article.department_slug = dept
        article.subject_slug = slugify(body.subject_slug, max_len=100)
        article.subject_title = body.subject_title.strip()
        article.unit_number = body.unit_number
        article.title = body.title.strip()
        article.summary = body.summary.strip()
        article.difficulty = (
            body.difficulty.strip() if body.difficulty.strip() in ALLOWED_DIFFICULTIES else "Beginner"
        )
        article.reading_time_mins = body.reading_time_mins
        article.content_json = body.content_json

        if body.status:
            next_status = body.status.strip().lower()
            if next_status not in ALLOWED_ARTICLE_STATUSES:
                raise HTTPException(status_code=400, detail="Invalid article status.")
            article.status = next_status
            if next_status == "published" and not article.published_at:
                article.published_at = now_utc()
            if next_status == "published":
                article.review_note = ""

        if body.review_note is not None and article.status != "published":
            article.review_note = body.review_note.strip()

        db.commit()
        db.refresh(article)
        return {
            "message": f"Guide updated ({article.status}).",
            "article": serialize_article_card(article, creator),
        }

    @router.post("/api/admin/articles/{article_id}/status")
    def admin_change_article_status(
        article_id: int,
        body: AdminArticleStatusRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        article = db.query(TopicArticle).filter(TopicArticle.id == article_id).first()
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")

        article.status = body.status
        if body.status == "published":
            article.review_note = ""
            if not article.published_at:
                article.published_at = now_utc()
        elif body.review_note.strip():
            article.review_note = body.review_note.strip()

        db.commit()
        return {"message": f"Article status changed to {article.status}.", "status": article.status}

    @router.delete("/api/admin/articles/{article_id}")
    def admin_delete_article(
        article_id: int,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        article = db.query(TopicArticle).filter(TopicArticle.id == article_id).first()
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")
        db.delete(article)
        db.commit()
        return {"message": "Article deleted permanently.", "id": article_id}

    @router.post("/api/admin/articles/{article_id}/review")
    def admin_review_article(
        article_id: int,
        body: ReviewDecisionRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        article = db.query(TopicArticle).filter(TopicArticle.id == article_id).first()
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")

        if body.decision == "approve":
            article.status = "published"
            article.review_note = ""
            if not article.published_at:
                article.published_at = now_utc()
        elif body.decision == "changes_requested":
            article.status = "changes_requested"
            article.review_note = body.review_note.strip() or "Please review formatting and accuracy."
        else:
            article.status = "rejected"
            article.review_note = body.review_note.strip() or "Does not meet BodhSetu quality guidelines."

        db.commit()
        return {"message": f"Article marked as {article.status}.", "status": article.status}

    @router.post("/api/admin/monetization/calculate-pool")
    def admin_calculate_monthly_ad_pool(
        body: CalculateAdPoolRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        if not MONTH_RE.match(body.month_key):
            raise HTTPException(status_code=400, detail="month_key must be YYYY-MM.")

        month_prefix = f"{body.month_key}%"
        rows = (
            db.query(TopicArticle.creator_id, func.count(ArticleViewDaily.id))
            .join(TopicArticle, TopicArticle.id == ArticleViewDaily.article_id)
            .filter(
                ArticleViewDaily.view_date.like(month_prefix),
                TopicArticle.status == "published",
            )
            .group_by(TopicArticle.creator_id)
            .all()
        )

        total_views = sum(int(count) for _, count in rows)
        effective_rpm = (
            round((body.total_adsense_inr / total_views) * 1000.0, 2)
            if total_views > 0
            else 0.0
        )

        pool = (
            db.query(MonthlyAdPool)
            .filter(MonthlyAdPool.month_key == body.month_key)
            .first()
        )
        if pool:
            pool.total_adsense_inr = body.total_adsense_inr
            pool.total_verified_views = total_views
            pool.effective_rpm = effective_rpm
            pool.notes = body.notes.strip()
            pool.calculated_at = now_utc()
        else:
            pool = MonthlyAdPool(
                month_key=body.month_key,
                total_adsense_inr=body.total_adsense_inr,
                total_verified_views=total_views,
                effective_rpm=effective_rpm,
                status="locked",
                notes=body.notes.strip(),
            )
            db.add(pool)

        payout_summary = []
        for creator_id, c_views in rows:
            c_views_int = int(c_views)
            gross = (
                (c_views_int / total_views) * body.total_adsense_inr
                if total_views > 0
                else 0.0
            )
            share_70 = round(gross * CREATOR_REVENUE_SHARE, 2)

            prior_unpaid = (
                db.query(func.coalesce(func.sum(PayoutLedger.creator_share_70_inr), 0.0))
                .filter(
                    PayoutLedger.creator_id == creator_id,
                    PayoutLedger.month_key != body.month_key,
                    PayoutLedger.status != "paid",
                )
                .scalar()
                or 0.0
            )
            cumulative_due = round(float(prior_unpaid) + share_70, 2)

            payout_profile = (
                db.query(CreatorPayoutProfile)
                .filter(CreatorPayoutProfile.creator_id == creator_id)
                .first()
            )
            in_hold, _ = (
                is_upi_in_security_hold(payout_profile.upi_updated_at)
                if payout_profile
                else (False, None)
            )

            if cumulative_due < MIN_PAYOUT_THRESHOLD_INR:
                ledger_status = "carry_forward"
            elif in_hold or not payout_profile:
                ledger_status = "hold_48h"
            else:
                ledger_status = "ready_to_pay"

            ledger = (
                db.query(PayoutLedger)
                .filter(
                    PayoutLedger.creator_id == creator_id,
                    PayoutLedger.month_key == body.month_key,
                )
                .first()
            )
            if ledger and ledger.status == "paid":
                continue

            if ledger:
                ledger.verified_views = c_views_int
                ledger.gross_earning_inr = round(gross, 2)
                ledger.creator_share_70_inr = share_70
                ledger.status = ledger_status
            else:
                ledger = PayoutLedger(
                    creator_id=creator_id,
                    month_key=body.month_key,
                    verified_views=c_views_int,
                    gross_earning_inr=round(gross, 2),
                    creator_share_70_inr=share_70,
                    status=ledger_status,
                )
                db.add(ledger)

            payout_summary.append(
                {
                    "creator_id": creator_id,
                    "verified_views": c_views_int,
                    "creator_share_70_inr": share_70,
                    "cumulative_due_inr": cumulative_due,
                    "status": ledger_status,
                }
            )

        db.commit()
        return {
            "month_key": body.month_key,
            "total_adsense_inr": body.total_adsense_inr,
            "total_verified_views": total_views,
            "effective_rpm": effective_rpm,
            "creators_calculated": len(payout_summary),
            "breakdown": payout_summary,
        }

    @router.get("/api/admin/payouts/pending")
    def admin_get_pending_payouts(
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        """Decrypts UPI strictly for authenticated Admin during manual bank/UPI transfer."""
        rows = (
            db.query(PayoutLedger, Creator, CreatorPayoutProfile)
            .join(Creator, Creator.id == PayoutLedger.creator_id)
            .outerjoin(CreatorPayoutProfile, CreatorPayoutProfile.creator_id == Creator.id)
            .filter(PayoutLedger.status != "paid")
            .order_by(PayoutLedger.month_key.desc())
            .all()
        )
        items = []
        for ledger, creator, payout in rows:
            in_hold, hold_until = (
                is_upi_in_security_hold(payout.upi_updated_at) if payout else (False, None)
            )
            items.append(
                {
                    "ledger_id": ledger.id,
                    "month_key": ledger.month_key,
                    "creator_handle": creator.handle,
                    "creator_name": creator.display_name,
                    "creator_email": creator.user_email,
                    "verified_views": ledger.verified_views,
                    "creator_share_70_inr": ledger.creator_share_70_inr,
                    "status": ledger.status,
                    "account_holder_name": payout.account_holder_name if payout else "",
                    "upi_id": decrypt_secret(payout.upi_id_encrypted) if payout and not in_hold else None,
                    "upi_masked": payout.upi_masked if payout else "Not configured",
                    "in_48h_hold": in_hold,
                    "hold_until": hold_until,
                }
            )
        return {"pending_payouts": items}

    @router.post("/api/admin/payouts/{ledger_id}/mark-paid")
    def admin_mark_payout_paid(
        ledger_id: int,
        body: MarkPayoutPaidRequest,
        _admin: str = Depends(require_admin),
        db: Session = Depends(get_db),
    ):
        ledger = db.query(PayoutLedger).filter(PayoutLedger.id == ledger_id).first()
        if not ledger:
            raise HTTPException(status_code=404, detail="Payout record not found.")

        if ledger.status == "paid":
            raise HTTPException(
                status_code=409,
                detail="This payout has already been marked as paid.",
            )

        payout = (
            db.query(CreatorPayoutProfile)
            .filter(CreatorPayoutProfile.creator_id == ledger.creator_id)
            .first()
        )
        if not payout:
            raise HTTPException(status_code=400, detail="Creator has not configured UPI yet.")

        in_hold, hold_until = is_upi_in_security_hold(payout.upi_updated_at)
        if in_hold:
            raise HTTPException(
                status_code=409,
                detail=f"Payout blocked by 48-hour UPI security hold until {hold_until}.",
            )

        ledger.status = "paid"
        ledger.utr_reference = body.utr_reference.strip()
        ledger.paid_at = now_utc()
        db.commit()
        return {
            "message": "Payout marked as paid.",
            "ledger_id": ledger.id,
            "utr_reference": ledger.utr_reference,
        }

    return router