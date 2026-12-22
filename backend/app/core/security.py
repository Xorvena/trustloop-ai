import hashlib
import hmac
import time
from collections import defaultdict, deque

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.session import get_db
from app.models import User, utcnow

_bearer = HTTPBearer(auto_error=False)


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode()[:72], bcrypt.gensalt()).decode()


def verify_password(pw: str, hashed: str) -> bool:
    return bcrypt.checkpw(pw.encode()[:72], hashed.encode())


def _secret() -> str:
    s = get_settings()
    if not s.jwt_secret or len(s.jwt_secret) < 16:
        raise HTTPException(503, "JWT_SECRET is not configured (min 16 chars).")
    return s.jwt_secret


# Verified against when the e-mail is unknown so that unknown-user and wrong-password logins cost the same bcrypt work. It is a
# PRECOMPUTED, valid bcrypt hash of a throw-away string (not any user's password), so even the first unknown-e-mail login after process
# start performs exactly one verification and no hash generation. Its work factor (12) must match hash_password(); a test enforces that.
_DUMMY_HASH = "$2b$12$U66gNtQoctTA1XoxZGMlZOGx1J0aRxUj7Ck2EI6x3JAchm3vvIwri"


def dummy_verify(pw: str) -> None:
    verify_password(pw, _DUMMY_HASH)


def email_ref(email: str) -> str:
    """Keyed, truncated reference for correlating failed logins in the audit log without storing the e-mail address."""
    return hmac.new(_secret().encode(), email.strip().lower().encode(), hashlib.sha256).hexdigest()[:16]


def create_token(user: "User") -> str:
    s = get_settings()
    exp = int(time.time()) + s.jwt_expire_minutes * 60
    return jwt.encode({"sub": user.id, "exp": exp, "tv": user.token_version or 0}, _secret(), algorithm="HS256")


def current_user(cred: HTTPAuthorizationCredentials | None = Depends(_bearer), db: Session = Depends(get_db)) -> User:
    if not cred:
        raise HTTPException(401, "Not authenticated.")
    try:
        claims = jwt.decode(cred.credentials, _secret(), algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid or expired token.")
    sub = claims.get("sub")
    user = db.get(User, sub) if isinstance(sub, str) else None
    if not user:
        raise HTTPException(401, "Unknown user.")
    # Tokens issued before token_version existed carry no `tv` claim and count as version 0.
    tv = claims.get("tv", 0)
    if not isinstance(tv, int) or isinstance(tv, bool) or tv != (user.token_version or 0):
        raise HTTPException(401, "Token has been revoked. Please sign in again.")
    return user


# --- in-memory sliding-window rate limiter (single process; use Redis for multi-instance production) ---
_hits: dict[str, deque] = defaultdict(deque)


def rate_limit(name: str, limit: int, per_seconds: int = 60):
    def dep(request: Request):
        if not get_settings().rate_limit_enabled:
            return
        key = f"{name}:{request.client.host if request.client else 'unknown'}"
        now = time.time()
        q = _hits[key]
        while q and q[0] < now - per_seconds:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "Too many requests. Please slow down.")
        q.append(now)
    return dep


def reset_rate_limits() -> None:
    _hits.clear()
