"""密码哈希、CSRF 与表单辅助。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from typing import Any

from fastapi import HTTPException, Request, status
from starlette.datastructures import FormData

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf")
    if not expected or not submitted or not hmac.compare_digest(str(expected), str(submitted)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="表单已失效，请刷新页面后重试")


async def form_with_csrf(request: Request) -> FormData:
    form = await request.form()
    verify_csrf(request, form.get("csrf_token"))  # type: ignore[arg-type]
    return form


def flash(request: Request, level: str, message: str) -> None:
    request.session.setdefault("flashes", []).append([level, message])


def pop_flashes(request: Request) -> list[tuple[str, str]]:
    flashes: list[Any] = request.session.pop("flashes", [])
    return [(str(level), str(message)) for level, message in flashes]


def clean_text(value: Any, max_len: int = 200) -> str:
    text = str(value or "").strip()
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:max_len]


def normalize_email(value: Any) -> str:
    return clean_text(value, 254).lower()


def is_valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match(value))


def password_problem(password: str) -> str | None:
    if len(password) < 8:
        return "密码长度至少 8 位"
    if len(password) > 128:
        return "密码过长（最多 128 位）"
    return None
