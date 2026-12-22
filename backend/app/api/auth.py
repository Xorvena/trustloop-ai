from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.core.security import (create_token, current_user, dummy_verify, email_ref, hash_password, rate_limit,
                               verify_password)
from app.database.session import get_db
from app.models import User
from app.schemas.schemas import LoginIn, RegisterIn, TokenOut, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", response_model=TokenOut, status_code=201, dependencies=[Depends(rate_limit("auth", 10))])
def register(body: RegisterIn, db: Session = Depends(get_db)):
    if db.scalars(select(User).where(User.email == body.email.lower())).first():
        raise HTTPException(409, "Email already registered.")
    u = User(email=body.email.lower(), name=body.name, password_hash=hash_password(body.password), token_version=0)
    db.add(u)
    db.flush()
    audit.record(db, action="user.registered", actor=f"user:{u.id}", user_id=u.id)
    db.commit()
    return TokenOut(access_token=create_token(u), user=UserOut.model_validate(u))


@router.post("/login", response_model=TokenOut, dependencies=[Depends(rate_limit("auth", 10))])
def login(body: LoginIn, db: Session = Depends(get_db)):
    u = db.scalars(select(User).where(User.email == body.email.lower())).first()
    if u is None:
        dummy_verify(body.password)  # same bcrypt cost as a real check: response time does not reveal whether the e-mail exists
        ok = False
    else:
        ok = verify_password(body.password, u.password_hash)
    if not ok:
        # Never record the password or the e-mail address. Unknown accounts get a keyed reference only (no user_id, so no
        # user can see them); a failed attempt on a real account is attached to it so its owner can see it in their audit log.
        audit.record(db, action="auth.login_failed", actor="anonymous", user_id=u.id if u else None,
                     details={"reason": "invalid_credentials", "email_ref": email_ref(body.email)})
        db.commit()
        raise HTTPException(401, "Invalid email or password.")
    return TokenOut(access_token=create_token(u), user=UserOut.model_validate(u))


@router.post("/logout", status_code=200)
def logout(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Revokes every token issued to this user so far (token_version + 1, applied atomically in SQL)."""
    db.execute(update(User).where(User.id == user.id).values(token_version=User.token_version + 1))
    audit.record(db, action="user.logout", actor=f"user:{user.id}", user_id=user.id)
    db.commit()
    return {"status": "logged_out"}


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return user
