"""会话与访问控制。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, status

from . import config
from .db import get_db


@dataclass(frozen=True)
class CurrentUser:
    id: int
    email: str
    name: str
    department: str
    role: str
    is_active: bool
    must_change_password: bool

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _row_to_user(row: dict[str, Any]) -> CurrentUser:
    return CurrentUser(
        id=int(row["id"]),
        email=str(row["email"]),
        name=str(row["name"]),
        department=str(row["department"]),
        role=str(row["role"]),
        is_active=bool(row["is_active"]),
        must_change_password=bool(row["must_change_password"]),
    )


def get_user_by_id(user_id: int) -> CurrentUser | None:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
    return _row_to_user(row) if row else None


def get_user_by_email(email: str) -> dict[str, Any] | None:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE lower(email) = lower(%s)", (email,))
            return cur.fetchone()


def current_user(request: Request) -> CurrentUser | None:
    cached = getattr(request.state, "user", None)
    if cached is not None:
        return cached
    user_id = request.session.get("uid")
    if not user_id:
        return None
    user = get_user_by_id(int(user_id))
    if user is None or not user.is_active:
        request.session.pop("uid", None)
        return None
    request.state.user = user
    return user


def require_user(request: Request) -> CurrentUser:
    user = current_user(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="请先登录",
        )
    return user


def require_admin(request: Request) -> CurrentUser:
    user = require_user(request)
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    return user


def login_session(request: Request, user_id: int) -> None:
    request.session.clear()
    request.session["uid"] = user_id
    request.session["csrf"] = None


def logout_session(request: Request) -> None:
    request.session.clear()


def display_context(request: Request, **extra) -> dict:
    user = current_user(request)
    base = {
        "app_name": config.APP_NAME,
        "app_subtitle": config.APP_SUBTITLE,
        "user": user,
        "csrf_token": "",
    }
    base.update(extra)
    return base
