"""JWT creation/verification and refresh-token hash helpers.

Moved verbatim from service.py; behaviour is unchanged.
"""

from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import HTTPException, status

from app.core.config import settings

def _now() -> datetime:
    return datetime.now(timezone.utc)

def create_access_token(roll_no: str, name: str, user_type: str = "student") -> str:
    payload = {
        "sub": roll_no,
        "name": name,
        "role": user_type,
        "user_type": user_type,
        "type": "access",
        "iat": _now(),
        "exp": _now() + timedelta(minutes=settings.ACCESS_TOKEN_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

def create_refresh_token(roll_no: str, jti: str) -> str:
    """
    The `jti` (JWT ID) is a random token we generate, embed in the JWT, and hash
    for storage. On the next /auth/refresh call we extract `jti` from the decoded
    claims and bcrypt.checkpw it against the stored hash.

    This means the thing we're verifying is: did this specific device produce the
    token we last issued? The JWT signature already protects the jti from tampering.
    """
    payload = {
        "sub": roll_no,
        "type": "refresh",
        "jti": jti,
        "iat": _now(),
        "exp": _now() + timedelta(days=settings.REFRESH_TOKEN_TTL_DAYS),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

def decode_token(token: str) -> dict:
    """
    Decode and validate a JWT signature and expiry.
    Raises HTTPException 401 on any failure.

    We explicitly pass algorithms= to prevent algorithm confusion attacks
    (an attacker swapping "HS256" to "none" in the header).
    """
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

def _hash_token(raw_token: str) -> str:
    return bcrypt.hashpw(raw_token.encode(), bcrypt.gensalt()).decode()

def _verify_token_hash(raw_token: str, stored_hash: str) -> bool:
    return bcrypt.checkpw(raw_token.encode(), stored_hash.encode())
