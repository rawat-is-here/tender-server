import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import User
from app.db.users import get_user_by_id

SESSION_COOKIE_NAME = "pnc_session"
DISPLAY_NAME_COOKIE_NAME = "pnc_display_name"
OAUTH_STATE_COOKIE_NAME = "pnc_oauth_state"
_SESSION_TTL_SECONDS = 60 * 60 * 24 * 7
_OAUTH_STATE_TTL_SECONDS = 60 * 10

_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


class GoogleOAuthError(RuntimeError):
    """Raised when Google OAuth configuration, token exchange, or verification fails."""


@dataclass(frozen=True, slots=True)
class GoogleUserInfo:
    sub: str
    email: str
    email_verified: bool
    name: str
    picture: str | None = None


def _sign_token(payload: str) -> str:
    sig = hmac.new(
        settings.session_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{sig}"


def _verify_token(token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(
        settings.session_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return payload


def create_session_cookie(username: str, *, user_id: int | None = None) -> str:
    """Create a signed session token carrying display identity and optional DB user_id."""
    exp = int(time.time()) + _SESSION_TTL_SECONDS
    encoded_name = base64.urlsafe_b64encode(username.encode("utf-8")).decode("ascii")
    payload = json.dumps(
        {"u": encoded_name, "uid": user_id, "exp": exp},
        separators=(",", ":"),
    )
    return _sign_token(base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii"))


def _parse_session_payload(token: str | None) -> tuple[str, int | None] | None:
    raw = _verify_token(token)
    if not raw:
        return None
    # Support legacy "username|exp" format as well as JSON payload
    if "|" in raw:
        username, exp_str = raw.rsplit("|", 1)
        try:
            if int(exp_str) < int(time.time()):
                return None
        except ValueError:
            return None
        cleaned = username.strip()
        return (cleaned, None) if cleaned else None

    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        exp = int(data.get("exp") or 0)
        if exp < int(time.time()):
            return None
        uname = base64.urlsafe_b64decode(str(data.get("u") or "").encode("ascii")).decode("utf-8").strip()
        uid_raw = data.get("uid")
        uid = int(uid_raw) if uid_raw is not None else None
        if not uname and uid is None:
            return None
        return uname or f"user-{uid}", uid
    except Exception:
        return None


def verify_session_cookie(token: str | None) -> str | None:
    parsed = _parse_session_payload(token)
    return parsed[0] if parsed is not None else None


def get_current_user_id(request: Request) -> int | None:
    """Return the authenticated DB user_id from the session cookie, or None."""
    parsed = _parse_session_payload(request.cookies.get(SESSION_COOKIE_NAME))
    return parsed[1] if parsed is not None else None


def get_current_user(request: Request, db: Session) -> User | None:
    """Resolve the active User ORM row for the current request, if user-backed."""
    uid = get_current_user_id(request)
    if uid is None:
        return None
    user = get_user_by_id(db, uid)
    if user is None or not user.is_active:
        return None
    return user


def create_name_cookie(display_name: str) -> str:
    encoded = base64.urlsafe_b64encode(display_name.encode("utf-8")).decode("ascii")
    return _sign_token(encoded)


def read_name_cookie(request: Request) -> str:
    raw = _verify_token(request.cookies.get(DISPLAY_NAME_COOKIE_NAME))
    if not raw:
        return ""
    try:
        return base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def is_google_oauth_configured() -> bool:
    """Return True when Google OAuth client ID and secret are configured."""
    return bool(settings.google_client_id.strip() and settings.google_client_secret.strip())


def resolve_google_redirect_uri(request: Request) -> str:
    """Determine the OAuth callback URL from explicit config or current request."""
    if settings.google_redirect_uri.strip():
        return settings.google_redirect_uri.strip()
    if settings.public_base_url.strip():
        return f"{settings.public_base_url.strip().rstrip('/')}/auth/google/callback"
    return str(request.url_for("google_auth_callback"))


def generate_oauth_state() -> str:
    """Generate a cryptographically random OAuth2 state token."""
    return secrets.token_urlsafe(32)


def create_oauth_state_cookie(state: str) -> str:
    """Sign an OAuth2 state value with a short expiration timestamp."""
    exp = int(time.time()) + _OAUTH_STATE_TTL_SECONDS
    return _sign_token(f"{state}|{exp}")


def verify_oauth_state_cookie(cookie_token: str | None, state_param: str | None) -> bool:
    """Validate that the returned OAuth state matches the signed short-lived state cookie."""
    if not state_param:
        return False
    raw = _verify_token(cookie_token)
    if not raw or "|" not in raw:
        return False
    expected_state, exp_str = raw.rsplit("|", 1)
    try:
        if int(exp_str) < int(time.time()):
            return False
    except ValueError:
        return False
    return hmac.compare_digest(expected_state, state_param)


def build_google_authorize_url(redirect_uri: str, state: str) -> str:
    """Construct the Google OAuth 2.0 authorization redirect URL."""
    if not is_google_oauth_configured():
        raise GoogleOAuthError("Google Sign-In is not configured.")
    params = {
        "client_id": settings.google_client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"{_GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_google_code_for_userinfo(
    code: str,
    redirect_uri: str,
    *,
    http_client: httpx.Client | None = None,
) -> GoogleUserInfo:
    """Exchange an authorization code for a verified Google user profile."""
    if not is_google_oauth_configured():
        raise GoogleOAuthError("Google Sign-In is not configured.")
    if not code or not code.strip():
        raise GoogleOAuthError("Missing authorization code from Google.")

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        token_resp = client.post(
            _GOOGLE_TOKEN_URL,
            data={
                "code": code.strip(),
                "client_id": settings.google_client_id.strip(),
                "client_secret": settings.google_client_secret.strip(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if token_resp.status_code != 200:
            raise GoogleOAuthError(f"Google token exchange failed (HTTP {token_resp.status_code}).")
        token_data = token_resp.json()
        access_token = str(token_data.get("access_token") or "").strip()
        if not access_token:
            raise GoogleOAuthError("Google token response did not contain an access token.")

        user_resp = client.get(
            _GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if user_resp.status_code != 200:
            raise GoogleOAuthError(f"Google userinfo fetch failed (HTTP {user_resp.status_code}).")
        profile = user_resp.json()
    except GoogleOAuthError:
        raise
    except Exception as exc:
        raise GoogleOAuthError(f"Google OAuth communication error: {exc}") from exc
    finally:
        if owns_client:
            client.close()

    sub = str(profile.get("sub") or "").strip()
    email = str(profile.get("email") or "").strip().lower()
    email_verified = bool(profile.get("email_verified"))
    name = str(profile.get("name") or "").strip() or (email.split("@", 1)[0] if email else "")
    picture = str(profile.get("picture") or "").strip() or None

    if not sub or not email:
        raise GoogleOAuthError("Google profile did not include sub and email.")
    if not email_verified:
        raise GoogleOAuthError("Google account email must be verified.")

    return GoogleUserInfo(
        sub=sub,
        email=email,
        email_verified=email_verified,
        name=name,
        picture=picture,
    )


def require_web_auth(request: Request) -> str:
    """Authenticate via signed session cookie; redirect unauthenticated browsers to login/welcome."""
    cookie_user = verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME))
    if cookie_user is not None:
        return cookie_user

    accept = (request.headers.get("accept") or "").lower()
    if request.method == "GET" and "text/html" in accept:
        target = "/login" if is_google_oauth_configured() else "/welcome"
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": target},
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
    )
