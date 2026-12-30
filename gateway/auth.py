import os
import secrets
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
import jwt
from asyncpg import PostgresError
from databases import Database
from fastapi import HTTPException, Header
from dataclasses import dataclass

from db import database
from rate_limit import positive_policy

def load_signing_secret() -> str:
    value = os.getenv("JWT_SECRET", "")
    if (len(value.strip().encode("utf-8")) < 32 or value.strip().lower() in {
        "change-me-in-production", "your-very-long-random-secret-key-here",
        "your-secret-key", "your-jwt-secret", "replace-me", "changeme",
    }):
        raise RuntimeError("JWT_SECRET must be a non-placeholder secret of at least 32 UTF-8 bytes")
    return value


SECRET_KEY = load_signing_secret()
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours


@dataclass
class ApiKeyRecord:
    id: str
    user_id: str
    rate_limit_per_min: int
    is_admin: bool = False


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def create_access_token(user_id: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode({"sub": user_id, "exp": expire}, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> Optional[str]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload.get("sub")
    except jwt.PyJWTError:
        return None


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


async def create_api_key(
    db: Database, user_id: str, rate_limit_per_min: int = 60, is_admin: bool = False
) -> str:
    raw_key = secrets.token_urlsafe(32)
    key_hash = _hash_key(raw_key)
    if not 1 <= rate_limit_per_min <= 1000:
        raise HTTPException(422, "Key rate limit must be between 1 and 1000")
    async with db.transaction():
        owner = await db.fetch_one('SELECT id FROM users WHERE id=:id FOR UPDATE', {'id': user_id})
        if owner is None:
            raise HTTPException(401, 'Unknown account')
        active = await db.fetch_val('SELECT count(*) FROM api_keys WHERE user_id=:id AND revoked=FALSE', {'id': user_id})
        if active >= positive_policy('MAX_ACTIVE_KEYS_PER_USER', 5):
            raise HTTPException(409, 'Active API key limit reached')
        await db.execute(
            """INSERT INTO api_keys (user_id, key_hash, rate_limit_per_min, is_admin)
               VALUES (:user_id, :key_hash, :rate_limit_per_min, :is_admin)""",
            {"user_id": user_id, "key_hash": key_hash,
             "rate_limit_per_min": rate_limit_per_min, "is_admin": is_admin},
        )
    return raw_key


async def list_api_keys(db, user_id):
    return await db.fetch_all('SELECT id, created_at, rate_limit_per_min, revoked FROM api_keys WHERE user_id=:id ORDER BY created_at, id', {'id': user_id})


async def revoke_api_key(db, user_id, key_id):
    return await db.fetch_val('UPDATE api_keys SET revoked=TRUE WHERE id=:id AND user_id=:owner AND is_admin=FALSE RETURNING id',
                               {'id': key_id, 'owner': user_id})


async def lookup_key(db: Database, raw_key: str) -> Optional[ApiKeyRecord]:
    key_hash = _hash_key(raw_key)
    try:
        row = await db.fetch_one(
            "SELECT id, user_id, rate_limit_per_min, is_admin FROM api_keys WHERE key_hash = :h AND revoked = FALSE",
            {"h": key_hash},
        )
    except (PostgresError, OSError):
        raise HTTPException(503, 'Authentication service unavailable') from None
    if not row:
        return None
    return ApiKeyRecord(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        rate_limit_per_min=row["rate_limit_per_min"],
        is_admin=row["is_admin"],
    )


_lookup_key = lookup_key


def _extract_bearer(authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    return authorization.removeprefix("Bearer ").strip()


async def verify_api_key(authorization: Optional[str] = Header(None)) -> ApiKeyRecord:
    raw_key = _extract_bearer(authorization)
    record = await lookup_key(database, raw_key)
    if not record:
        raise HTTPException(401, "Invalid or revoked API key")
    return record


async def verify_admin_key(authorization: Optional[str] = Header(None)) -> ApiKeyRecord:
    record = await verify_api_key(authorization)
    if not record.is_admin:
        raise HTTPException(403, "Admin key required")
    return record
