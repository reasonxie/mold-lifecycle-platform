from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.auth import get_optional_user
from app.config import APP_TITLE, APP_VERSION
from app.db import get_db
from app.models import OrgUnit, User

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["web"])


def _ctx(request: Request, user: Optional[User], db: Session, **extra):
    active_org = getattr(request.state, "active_org", None) or (user.org_id if user else "ORG-PLT-A")
    orgs = db.query(OrgUnit).all()
    cur_org = next((o for o in orgs if o.org_id == active_org), None)
    return {
        "request": request,
        "app_title": APP_TITLE,
        "app_version": APP_VERSION,
        "user": user,
        "active_org_id": active_org,
        "active_org_name": cur_org.org_name if cur_org else active_org,
        "orgs": orgs,
        **extra,
    }


@router.get("/", response_class=HTMLResponse)
def page_root(request: Request, user: Optional[User] = Depends(get_optional_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    return RedirectResponse("/admin", status_code=302)


@router.get("/login", response_class=HTMLResponse)
def page_login(request: Request, user: Optional[User] = Depends(get_optional_user), db: Session = Depends(get_db)):
    if user:
        return RedirectResponse("/admin", status_code=302)
    return templates.TemplateResponse(request, "login.html", _ctx(request, None, db))


@router.get("/admin", response_class=HTMLResponse)
def page_admin(request: Request, user: Optional[User] = Depends(get_optional_user), db: Session = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse(request, "admin.html", _ctx(request, user, db))


@router.get("/pda", response_class=HTMLResponse)
def page_pda(request: Request, user: Optional[User] = Depends(get_optional_user), db: Session = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse(request, "pda.html", _ctx(request, user, db))


@router.get("/pad", response_class=HTMLResponse)
def page_pad(request: Request, user: Optional[User] = Depends(get_optional_user), db: Session = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    # Unified clean field scan terminal works on PDA, PAD, and mobile!
    return templates.TemplateResponse(request, "pda.html", _ctx(request, user, db))


@router.get("/screen", response_class=HTMLResponse)
def page_screen(
    request: Request,
    org_id: str = "ORG-PLT-A",
    user: Optional[User] = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(request, "screen.html", _ctx(request, user, db, screen_org_id=org_id))
