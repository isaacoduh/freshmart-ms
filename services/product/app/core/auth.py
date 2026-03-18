from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

import jwt as pyjwt
from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import get_settings

security = HTTPBearer(auto_error=False)

class TokenPayload:
    """decoded JWT payload"""

    def __init__(self, sub: str, role: str):
        self.user_id = UUID(sub)
        self.role = role


def create_access_token(user_id: str, role: str) -> str:
    """Create a signed JWT. Used for testing and by a future auth service."""
    settings = get_settings()
    payload = {
        "sub": user_id,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expiry_minutes),
        "iat": datetime.now(timezone.utc),
    }

    return pyjwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)

def verify_token(credentials: Annotated[HTTPAuthorizationCredentials | None, Security(security)] = None,) -> TokenPayload:
    """FASTAPI dependency - extracts and validates JWT from Authorization header"""
    if credentials is None:
        raise HTTPException(401, "Missing authorization header")
    settings = get_settings()
    try:
        payload = pyjwt.decode(
            credentials.credentials,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm]
        )
        return TokenPayload(sub=payload["sub"], role=payload["role"])
    except pyjwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except pyjwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token")
    
def require_role(*allowed_roles: str):
    """
    FastAPI dependency factory — restricts endpoint to specific roles.

    Usage:
        @router.post("/admin-only")
        async def admin_endpoint(user=Depends(require_role("admin", "finance_approver"))):
            ...
    """

    def checker(token: Annotated[TokenPayload, Depends(verify_token)]) -> TokenPayload:
        if token.role not in allowed_roles:
            raise HTTPException(403, f"Role '{token.role}' not permitted")
        return token
    
    return checker


def optional_auth(credentials: Annotated[HTTPAuthorizationCredentials | None, Security(security)] = None,) -> TokenPayload | None:
    """Returns token payload if present, None otherwise. For public endpoint"""
    if credentials is None:
        return None
    try:
        return verify_token(credentials)
    except HTTPException:
        return None