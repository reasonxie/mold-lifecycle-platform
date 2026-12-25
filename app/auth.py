from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import Depends, HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.config import SECRET_KEY, SESSION_COOKIE_NAME, SESSION_MAX_AGE
from app.db import get_db
from app.models import AuditLog, User, utcnow

_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="mold-platform-auth")


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256$120000${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iters, salt, hex_dk = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iters))
        return hmac.compare_digest(dk.hex(), hex_dk)
    except Exception:
        return False


def create_session_token(user: User, active_org: Optional[str] = None) -> str:
    return _serializer.dumps({
        "uid": user.id,
        "username": user.username,
        "org_id": active_org or user.org_id,
    })


def parse_session_token(token: str) -> Optional[dict]:
    try:
        return _serializer.loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None


def authenticate_user(db: Session, username: str, password: str, client_ip: str = "") -> User:
    user = db.query(User).filter(User.username == username.strip()).first()
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not user.is_active or user.hr_status == "DEPARTED":
        raise HTTPException(status_code=403, detail="该账号已停用或已在 HR 系统中离职销户")
    if user.locked_until and user.locked_until > utcnow():
        raise HTTPException(status_code=429, detail=f"连续输错次数过多，账号已锁定至 {user.locked_until.strftime('%H:%M:%S')}")

    if not verify_password(password, user.password_hash):
        user.failed_login_count += 1
        if user.failed_login_count >= 5:
            user.locked_until = utcnow() + timedelta(minutes=15)
        db.commit()
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    user.failed_login_count = 0
    user.locked_until = None
    db.add(AuditLog(
        org_id=user.org_id,
        operator=f"{user.full_name}({user.username})",
        operator_roles=",".join(user.roles or []),
        action="USER_LOGIN",
        entity_type="USER",
        entity_code=user.username,
        reason="登录系统",
        client_ip=client_ip,
    ))
    db.commit()
    return user


def get_optional_user(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    data = parse_session_token(token)
    if not data:
        return None
    user = db.query(User).filter(User.id == data.get("uid")).first()
    if not user or not user.is_active or user.hr_status == "DEPARTED":
        return None
    request.state.active_org = data.get("org_id") or user.org_id
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_optional_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录系统")
    return user


def get_active_org(request: Request, user: User) -> str:
    return getattr(request.state, "active_org", None) or user.org_id


def require_roles(user: User, allowed: set[str]):
    user_roles = set(user.roles or [])
    if "ADMIN" in user_roles:
        return
    if not user_roles.intersection(allowed):
        raise HTTPException(
            status_code=403,
            detail=f"权限不足：此操作需要角色 {', '.join(sorted(allowed))}",
        )


def write_audit(
    db: Session,
    user: User,
    action: str,
    entity_type: str,
    entity_code: str,
    org_id: Optional[str] = None,
    before: Optional[dict] = None,
    after: Optional[dict] = None,
    reason: str = "",
    client_ip: str = "",
):
    db.add(AuditLog(
        org_id=org_id or user.org_id,
        operator=f"{user.full_name}({user.username})",
        operator_roles=",".join(user.roles or []),
        action=action,
        entity_type=entity_type,
        entity_code=entity_code,
        before_snapshot=before,
        after_snapshot=after,
        reason=reason,
        client_ip=client_ip,
    ))
