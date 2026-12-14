"""Login / logout web UI routes."""
import logging
from pathlib import Path

from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from pythowncloud.config import settings
from pythowncloud.auth import verify_password, create_session
from pythowncloud.s3_auth import is_s3_request, verify_s3_auth
from pythowncloud.infrastructure.schemas.s3_xml import build_error
from pythowncloud.infrastructure.handlers.s3 import list_buckets_response

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


@router.get("/", include_in_schema=False)
async def root(request: Request):
    if not is_s3_request(request):
        return RedirectResponse(url="/browse/", status_code=302)
    try:
        await verify_s3_auth(request)
    except HTTPException as exc:
        code = exc.detail if exc.detail in ("SignatureDoesNotMatch", "InvalidAccessKeyId") else "AccessDenied"
        return Response(
            content=build_error(code, str(exc.detail)),
            media_type="application/xml",
            status_code=403,
        )
    return list_buckets_response()


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request):
    return templates.TemplateResponse(
        "login.html", {"request": request, "error": None, "show_logout": False}
    )


@router.post("/login", include_in_schema=False)
async def login(request: Request, password: str = Form(...)):
    if not verify_password(password):
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Invalid password", "show_logout": False},
            status_code=401,
        )
    if not request.app.state.container.sessions.available:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Database not configured", "show_logout": False},
            status_code=503,
        )
    token = await create_session(request)
    redirect = RedirectResponse(url="/browse/", status_code=303)
    redirect.set_cookie(
        key="session",
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        max_age=settings.session_ttl_days * 86400,
    )
    return redirect


@router.post("/logout", include_in_schema=False)
async def logout(request: Request, session: str | None = Cookie(default=None)):
    if session:
        await request.app.state.container.sessions.delete(session)
    redirect = RedirectResponse(url="/login", status_code=303)
    redirect.delete_cookie("session")
    return redirect
