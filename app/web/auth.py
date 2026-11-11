import base64
import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, status

from app.config import settings

SESSION_COOKIE_NAME = "pnc_session"
DISPLAY_NAME_COOKIE_NAME = "pnc_display_name"
_SESSION_TTL_SECONDS = 60 * 60 * 24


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


def create_session_cookie(username: str) -> str:
    exp = int(time.time()) + _SESSION_TTL_SECONDS
    return _sign_token(f"{username}|{exp}")


def verify_session_cookie(token: str | None) -> str | None:
    payload = _verify_token(token)
    if not payload or "|" not in payload:
        return None
    username, exp_str = payload.rsplit("|", 1)
    try:
        if int(exp_str) < int(time.time()):
            return None
    except ValueError:
        return None
    if not secrets.compare_digest(username, settings.web_username):
        return None
    return username


def verify_credentials(username: str, password: str) -> bool:
    user_ok = secrets.compare_digest(
        username.encode("utf-8"),
        settings.web_username.encode("utf-8"),
    )
    pass_ok = secrets.compare_digest(
        password.encode("utf-8"),
        settings.web_password.encode("utf-8"),
    )
    return user_ok and pass_ok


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


def _check_basic_auth(request: Request) -> str | None:
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    if not verify_credentials(username, password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return username


def require_web_auth(request: Request) -> str:
    """Authenticate via HTTP Basic or signed session cookie; redirect browsers to /welcome."""
    basic_user = _check_basic_auth(request)
    if basic_user is not None:
        return basic_user

    cookie_user = verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME))
    if cookie_user is not None:
        return cookie_user

    accept = (request.headers.get("accept") or "").lower()
    if request.method == "GET" and "text/html" in accept:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/welcome"},
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Basic"},
    )
