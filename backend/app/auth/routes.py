import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.auth.session import (
    check_session,
    clear_session_cookie,
    create_session_cookie,
    verify_login,
)
from app.core import config

router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/auth/login")
async def auth_login(body: LoginRequest, request: Request):
    if not config.AUTH_ENABLED:
        raise HTTPException(status_code=404, detail="Authentication is not enabled")
    if not verify_login(body.username, body.password):
        await asyncio.sleep(1)  # rate-limit brute-force attempts
        raise HTTPException(status_code=401, detail="Invalid credentials")
    response = JSONResponse({"ok": True})
    x_forwarded_proto = request.headers.get("x-forwarded-proto")
    if x_forwarded_proto:
        x_forwarded_proto = x_forwarded_proto.split(",")[0].strip().lower()
    is_https = request.url.scheme == "https" or x_forwarded_proto == "https"
    create_session_cookie(response, secure=is_https)
    return response


@router.post("/auth/logout")
def auth_logout():
    response = JSONResponse({"ok": True})
    clear_session_cookie(response)
    return response


@router.get("/auth/status")
def auth_status(request: Request):
    return {
        "auth_enabled": config.AUTH_ENABLED,
        "authenticated": not config.AUTH_ENABLED or check_session(request),
    }
