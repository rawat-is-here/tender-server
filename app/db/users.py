import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import User, UserPreference, utc_now


def normalize_email(email: str) -> str:
    """Normalize an email address for case-insensitive lookup and storage."""
    return (email or "").strip().lower()


def get_user_by_id(db: Session, user_id: int) -> User | None:
    """Fetch a user by primary key."""
    return db.get(User, user_id)


def get_user_by_google_sub(db: Session, google_sub: str) -> User | None:
    """Fetch a user by immutable Google OIDC subject identifier."""
    cleaned = (google_sub or "").strip()
    if not cleaned:
        return None
    return db.scalar(select(User).where(User.google_sub == cleaned))


def get_user_by_email(db: Session, email: str) -> User | None:
    """Fetch a user by normalized email address."""
    norm = normalize_email(email)
    if not norm:
        return None
    return db.scalar(select(User).where(User.email == norm))


def get_or_create_user_preference(
    db: Session,
    user: User,
    *,
    default_selected_websites: list[str] | None = None,
    now: datetime | None = None,
) -> UserPreference:
    """Return the user's preference row, creating one with sensible defaults if absent."""
    pref = db.scalar(select(UserPreference).where(UserPreference.user_id == user.id))
    if pref is not None:
        return pref

    current_time = now or utc_now()
    pref = UserPreference(
        user_id=user.id,
        selected_websites_json=list(default_selected_websites or []),
        feed_filters_json=None,
        alerts_enabled=True,
        alert_recipients=user.email,
        alert_filters_json={},
        whatsapp_enabled=False,
        whatsapp_recipients="",
        unsubscribe_token=secrets.token_urlsafe(24),
        updated_at=current_time,
    )
    db.add(pref)
    db.flush()
    return pref


def upsert_google_user(
    db: Session,
    *,
    google_sub: str,
    email: str,
    display_name: str = "",
    avatar_url: str | None = None,
    email_verified: bool = True,
    default_selected_websites: list[str] | None = None,
    now: datetime | None = None,
) -> User:
    """Create or update a Google-authenticated user and ensure their preference record exists."""
    sub_clean = (google_sub or "").strip()
    email_norm = normalize_email(email)
    if not sub_clean:
        raise ValueError("google_sub is required")
    if not email_norm or "@" not in email_norm:
        raise ValueError("Valid email is required")

    current_time = now or utc_now()
    user = get_user_by_google_sub(db, sub_clean)
    if user is None and email_verified:
        user = get_user_by_email(db, email_norm)

    cleaned_name = (display_name or "").strip() or email_norm.split("@", 1)[0]
    cleaned_avatar = (avatar_url or "").strip() or None

    if user is None:
        user = User(
            google_sub=sub_clean,
            email=email_norm,
            email_verified=bool(email_verified),
            display_name=cleaned_name,
            avatar_url=cleaned_avatar,
            role="USER",
            is_active=True,
            last_login_at=current_time,
            created_at=current_time,
            updated_at=current_time,
        )
        db.add(user)
        db.flush()
    else:
        if user.google_sub is None:
            user.google_sub = sub_clean
        user.email = email_norm
        user.email_verified = bool(email_verified)
        if cleaned_name:
            user.display_name = cleaned_name
        if cleaned_avatar is not None:
            user.avatar_url = cleaned_avatar
        user.last_login_at = current_time
        user.updated_at = current_time
        db.flush()

    get_or_create_user_preference(
        db,
        user,
        default_selected_websites=default_selected_websites,
        now=current_time,
    )
    return user


def get_active_alert_users(db: Session) -> list[tuple[User, UserPreference]]:
    """Return all active, verified users whose alerts are enabled alongside their preferences."""
    rows = db.execute(
        select(User, UserPreference)
        .join(UserPreference, UserPreference.user_id == User.id)
        .where(
            User.is_active.is_(True),
            User.email_verified.is_(True),
            UserPreference.alerts_enabled.is_(True),
        )
        .order_by(User.id.asc())
    ).all()
    return [(user, pref) for user, pref in rows]
