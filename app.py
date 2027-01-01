"""
Main FastAPI application for Your Proforma Sucks.

This module exposes a minimal set of endpoints that together form a
workable MVP for the YourProformaSucks.com service.  The goal of
this application is to give entrepreneurs a simple way to generate
financial projections ("pro formas"), export them to common formats,
store and recall them, and solicit AI-driven feedback via the
``/roast`` endpoint.  It also serves a few simple HTML pages (the
marketing landing page, a dashboard and a basic auth page) so the
service can be deployed as a self-contained web app without
depending on a separate frontend.

The code here is intentionally lightweight; database functions are
abstracted into ``database.py``, and the AI helper for roasting
models lives in ``agent.py``.  You can extend or replace those
modules without having to touch most of the routing logic defined
below.  For example, to add new endpoints or integrate with Stripe
checkout, you could drop the appropriate business logic into a
function and call it from within the route handler.

Usage:

    uvicorn app:app --host 0.0.0.0 --port 8000

"""

from __future__ import annotations

import html
import io
import math
import os
import re
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

import pandas as pd
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

import agent
import database

###############################################################################
# Models
###############################################################################


class ProFormaInput(BaseModel):
    """Input schema for generating a new pro forma.

    Fields here should match the parameters your business logic uses to
    create a projection.  For the MVP we assume a very simple model
    driven by a monthly revenue figure, an expected growth rate,
    customer acquisition cost (CAC) and gross margin percentage.  Feel
    free to add additional parameters (e.g. churn rate, burn rate,
    funding injections) as your needs evolve.
    """

    monthly_revenue: float = Field(ge=0)
    growth_rate: float = Field(default=0.05, ge=-1, le=1)
    cac: float = Field(default=100.0, ge=0)
    gross_margin: float = Field(default=0.75, ge=0, le=1)

    @field_validator("monthly_revenue", "growth_rate", "cac", "gross_margin")
    @classmethod
    def _finite_number(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
        return value


class RoastRequest(BaseModel):
    """Request body for the /roast endpoint."""

    summary: str | None = Field(default=None, max_length=20_000)
    model_id: str | None = Field(default=None, max_length=64)


class RegistrationRequest(BaseModel):
    """Request body for user registration."""

    username: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=256)


class LoginRequest(BaseModel):
    """Request body for login, including credentials from legacy releases."""

    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)


_BEARER_AUTHORIZATION = re.compile(r"(?i:bearer) ([A-Za-z0-9_-]{43})")
_SAFE_MODEL_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _looks_like_email(value: str) -> bool:
    """Return True when value has a single @, a dotted domain, and no spaces."""
    if value.count("@") != 1 or any(ch.isspace() for ch in value):
        return False
    local, domain = value.split("@", 1)
    if not local or not domain or domain.startswith(".") or domain.endswith("."):
        return False
    return "." in domain


_RATE_LIMITS = {
    "/login": (10, 60.0),
    "/register": (5, 60.0),
    "/partner-request": (10, 60.0),
    "/roast": (20, 60.0),
}
_RATE_MAX_KEYS = 10_000
_rate_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_rate_lock = threading.Lock()
_CSP = (
    "default-src 'self'; script-src 'none'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def reset_rate_limits() -> None:
    """Clear in-memory rate-limit counters. Used by tests."""
    with _rate_lock:
        _rate_hits.clear()


def _evict_expired_rate_limits(now: float) -> None:
    """Drop idle client buckets and keep the in-memory map bounded."""
    stale: list[tuple[str, str]] = []
    for key, hits in _rate_hits.items():
        window = _RATE_LIMITS.get(key[1], (0, 60.0))[1]
        while hits and now - hits[0] > window:
            hits.popleft()
        if not hits:
            stale.append(key)
    for key in stale:
        del _rate_hits[key]
    overflow = len(_rate_hits) - _RATE_MAX_KEYS
    if overflow > 0:
        oldest = sorted(_rate_hits, key=lambda item: _rate_hits[item][-1])[:overflow]
        for key in oldest:
            del _rate_hits[key]


def require_user(
    authorization: list[str] | None = Header(default=None),
) -> str:
    """Resolve a Bearer token to a user or reject the request."""
    if authorization is None or len(authorization) != 1:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    match = _BEARER_AUTHORIZATION.fullmatch(authorization[0])
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required"
        )
    username = database.resolve_session(match.group(1))
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
        )
    return username


def _safe_download_name(model_id: str, suffix: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", model_id) or "model"
    return f"proforma_{cleaned}.{suffix}"


###############################################################################
# Utility functions
###############################################################################


def create_projection(inputs: ProFormaInput) -> pd.DataFrame:
    """Create a very simple projection DataFrame from user inputs.

    The projection covers 12 months, applying a constant growth rate to
    the monthly revenue.  Gross margin is applied to compute gross
    profit, and CAC is aggregated separately for demonstration
    purposes.  Net cash flow is gross profit minus CAC.
    """
    months = list(range(1, 13))
    revenue = []
    current = inputs.monthly_revenue
    for _ in months:
        if not math.isfinite(current):
            raise ValueError("projection produced a non-finite revenue value")
        revenue.append(current)
        current *= 1 + inputs.growth_rate
    gross_profit = [rev * inputs.gross_margin for rev in revenue]
    cac_total = [inputs.cac] * len(months)
    net_cash_flow = [
        profit - cac for profit, cac in zip(gross_profit, cac_total, strict=True)
    ]
    df = pd.DataFrame(
        {
            "month": months,
            "revenue": revenue,
            "gross_profit": gross_profit,
            "cac": cac_total,
            "net_cash_flow": net_cash_flow,
        }
    )
    return df


def ensure_templates_loaded() -> None:
    """Ensure that the templates folder exists and contains basic files.

    If the expected HTML files don't exist (for example, when running
    locally from a fresh checkout), we create minimal placeholder
    versions so that the /marketing, /auth and /dashboard pages don't
    raise 404 errors.  These placeholders can be replaced with real
    designs as soon as they are available.
    """
    tpl_dir = os.path.join(os.path.dirname(__file__), "templates")
    os.makedirs(tpl_dir, exist_ok=True)
    placeholders = {
        "marketing.html": _DEFAULT_PAGE.format(
            title="Your Pro Forma Sucks",
            heading="Welcome to YourProformaSucks",
            body="Generate a simple pro forma, export it, and request a critique.",
        ),
        "auth.html": _DEFAULT_PAGE.format(
            title="Login or Register",
            heading="Login or Register",
            body="Use the API endpoints /register and /login to create a session.",
        ),
        "dashboard.html": _DEFAULT_PAGE.format(
            title="Your Dashboard",
            heading="Your Dashboard",
            body="Saved models are available through the authenticated API.",
        ),
    }
    for name, content in placeholders.items():
        path = os.path.join(tpl_dir, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)


_DEFAULT_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{
      margin: 0;
      font-family: Georgia, "Times New Roman", serif;
      background: #f7f4ef;
      color: #1b1b1b;
      line-height: 1.5;
    }}
    main {{
      max-width: 42rem;
      margin: 3rem auto;
      padding: 1.5rem;
      background: #ffffff;
      border: 1px solid #d7d1c7;
    }}
    h1 {{
      margin-top: 0;
      color: #111111;
    }}
    p {{
      color: #222222;
    }}
    a {{
      color: #0b3d91;
    }}
  </style>
</head>
<body>
  <main>
    <h1>{heading}</h1>
    <p>{body}</p>
  </main>
</body>
</html>
"""


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline browser security headers to every response."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if not request.url.path.startswith(_DOCS_PATHS):
            response.headers.setdefault("Content-Security-Policy", _CSP)
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Apply a simple in-memory POST rate limit to abuse-prone endpoints."""

    async def dispatch(self, request: Request, call_next) -> Response:
        rule = _RATE_LIMITS.get(request.url.path)
        if rule is not None and request.method == "POST":
            limit, window = rule
            client = request.client.host if request.client else "unknown"
            key = (client, request.url.path)
            now = time.monotonic()
            with _rate_lock:
                _evict_expired_rate_limits(now)
                hits = _rate_hits[key]
                while hits and now - hits[0] > window:
                    hits.popleft()
                if len(hits) >= limit:
                    return JSONResponse(
                        {"detail": "Rate limit exceeded"},
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    )
                hits.append(now)
        return await call_next(request)


###############################################################################
# Route handlers
###############################################################################


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Initialise local resources for the application lifecycle."""
    database.init_db()
    ensure_templates_loaded()
    yield


app = FastAPI(title="Your Proforma Sucks API", version="0.1.0", lifespan=lifespan)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(SecurityHeadersMiddleware)


@app.get("/marketing", response_class=HTMLResponse)
async def marketing_page() -> str:
    """Serve the marketing landing page."""
    tpl_path = os.path.join(os.path.dirname(__file__), "templates", "marketing.html")
    with open(tpl_path, "r", encoding="utf-8") as fh:
        return fh.read()


@app.get("/auth", response_class=HTMLResponse)
async def auth_page() -> str:
    """Serve the login/registration page."""
    tpl_path = os.path.join(os.path.dirname(__file__), "templates", "auth.html")
    with open(tpl_path, "r", encoding="utf-8") as fh:
        return fh.read()


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page() -> str:
    """Serve the user dashboard page.

    Saved models remain behind authenticated API routes.  This page is a
    static shell for the MVP.
    """
    tpl_path = os.path.join(os.path.dirname(__file__), "templates", "dashboard.html")
    with open(tpl_path, "r", encoding="utf-8") as fh:
        return fh.read()


@app.post("/register")
async def register(request: RegistrationRequest) -> JSONResponse:
    """Register a new user in the database."""
    success = database.create_user(request.username, request.password)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Unable to register user"
        )
    return JSONResponse({"message": "User registered successfully"})


@app.post("/login")
async def login(request: LoginRequest) -> JSONResponse:
    """Authenticate a user and return a short-lived opaque session token."""
    if not database.authenticate_user(request.username, request.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials"
        )
    token = database.create_session(request.username)
    return JSONResponse({"token": token})


@app.post("/generate")
async def generate_proforma(
    inputs: ProFormaInput, user: str = Depends(require_user)
) -> JSONResponse:
    """Generate a simple pro forma and persist it.

    Returns a model identifier that can be used to fetch the model
    later or request a roast.  The DataFrame is stored in the
    database as a binary blob (in CSV format) for simplicity.
    """
    try:
        df = create_projection(inputs)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    model_id = database.save_model(user, df)
    return JSONResponse(
        {"model_id": model_id, "message": "Model generated successfully"}
    )


@app.get("/export/xlsx/{model_id}")
async def export_xlsx(
    model_id: str, user: str = Depends(require_user)
) -> StreamingResponse:
    """Export a saved model to XLSX and return it as a download."""
    df = database.load_model(model_id, user)
    if df is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model not found")
    # Write DataFrame to Excel in memory
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="ProForma")
    out.seek(0)
    filename = _safe_download_name(model_id, "xlsx")
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/export/pdf/{model_id}")
async def export_pdf(
    model_id: str, user: str = Depends(require_user)
) -> StreamingResponse:
    """Export a saved model to PDF and return it as a download.

    The MVP generates a simple PDF from an escaped HTML table using
    PyMuPDF.  User-controlled identifiers are escaped before they are
    interpolated into the document.
    """
    df = database.load_model(model_id, user)
    if df is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model not found")
    import pymupdf

    html_table = df.to_html(index=False, escape=True)
    heading = html.escape(model_id if _SAFE_MODEL_ID.fullmatch(model_id) else "model")
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)  # A4
    text = f"<h1>Pro Forma {heading}</h1>" + html_table
    page.insert_htmlbox(page.rect, text)
    pdf_bytes = doc.write()
    doc.close()
    filename = _safe_download_name(model_id, "pdf")
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/roast")
async def roast(request: RoastRequest, user: str = Depends(require_user)) -> JSONResponse:
    """Send a pro forma or summary to the AI agent and return the critique."""
    summary = request.summary
    if request.model_id:
        df = database.load_model(request.model_id, user)
        if df is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Model not found"
            )
        # Derive a textual summary from the DataFrame (very naive)
        total_revenue = df["revenue"].sum()
        summary = summary or (
            f"A 12-month projection with total revenue of ${total_revenue:,.0f}."
        )
    if not summary:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Summary or model_id required",
        )
    critique = agent.roast(summary)
    return JSONResponse({"critique": critique})


@app.post("/partner-request")
async def partner_request(
    name: str = Query(min_length=1, max_length=200),
    email: str = Query(min_length=3, max_length=254),
    message: str = Query(min_length=1, max_length=5000),
) -> JSONResponse:
    """Store an accelerator/agency/VC inquiry in the database."""
    if not _looks_like_email(email):
        raise HTTPException(
            status_code=422,
            detail="A valid email address is required",
        )
    database.save_partner_request(name, email, message)
    return JSONResponse({"message": "Partner request submitted"})
