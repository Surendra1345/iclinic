"""Front desk login endpoints."""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from src.api.rest.dependencies import require_frontdesk
from src.core.services.auth_service import (
    account_limiter,
    create_token,
    credentials_valid,
    login_limiter,
)
from src.schemas.auth import LoginRequest, LoginResponse
from src.utils.security import client_ip

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/api/auth", tags=["Front desk login"])


@auth_router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, request: Request):
    client = client_ip(request)
    email = payload.email.strip().lower()
    address_key, account_key = f"address:{client}", f"account:{email}"
    if login_limiter.is_blocked(address_key) or account_limiter.is_blocked(account_key):
        raise HTTPException(status_code=429, detail="Too many failed attempts. Please wait a few minutes and try again.")
    if not credentials_valid(payload.email, payload.password):
        login_limiter.record_failure(address_key)
        account_limiter.record_failure(account_key)
        logger.warning("Failed front desk login for %s from %s", email, client)
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    login_limiter.reset(address_key)
    account_limiter.reset(account_key)
    token, ttl = create_token(payload.email)
    return LoginResponse(access_token=token, expires_in=ttl, email=payload.email.strip().lower())


@auth_router.get("/me")
async def me(email: str = Depends(require_frontdesk)):
    """Lets the dashboard check that its stored token is still valid."""
    return {"email": email, "role": "frontdesk"}
