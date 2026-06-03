"""FastAPI application assembly.

Wires routers, structured-logging middleware, and exception handlers that turn
failures into structured JSON (never a raw stack trace in a response):
  * DBUnavailable      -> 503 with {"error":"storage_unavailable", ...}
  * ValueError (ingest)-> 400 (e.g. oversized batch)
  * unhandled          -> 500 with a generic body + trace_id for log correlation
"""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .core.config import settings
from .core.logging import configure_logging, log_event, trace_id_var, RequestLoggingMiddleware
from .db import DBUnavailable, get_db
from .pos import get_pos
from .routers import events as events_router
from .routers import health as health_router
from .routers import stores as stores_router

configure_logging(settings.log_level)

app = FastAPI(
    title="Store Intelligence API",
    version="1.0.0",
    description="Ingest CCTV-derived behavioural events and expose real-time offline-store analytics.",
)
app.add_middleware(RequestLoggingMiddleware)


@app.on_event("startup")
def _startup() -> None:
    get_db()                       # initialise schema
    n = get_pos().load_csv(settings.pos_path)
    log_event(logging.INFO, "startup", pos_transactions_loaded=n, db_path=settings.db_path)


@app.exception_handler(DBUnavailable)
async def _db_unavailable(request: Request, exc: DBUnavailable):
    log_event(logging.ERROR, "db_unavailable", endpoint=request.url.path, detail=str(exc))
    return JSONResponse(
        status_code=503,
        content={"error": "storage_unavailable",
                 "detail": "the analytics store is temporarily unavailable; retry shortly",
                 "trace_id": trace_id_var.get()},
    )


@app.exception_handler(ValueError)
async def _bad_request(request: Request, exc: ValueError):
    return JSONResponse(
        status_code=400,
        content={"error": "bad_request", "detail": str(exc), "trace_id": trace_id_var.get()},
    )


@app.exception_handler(RequestValidationError)
async def _validation(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"error": "validation_error", "detail": exc.errors(), "trace_id": trace_id_var.get()},
    )


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    log_event(logging.ERROR, "unhandled_exception", endpoint=request.url.path,
              exc_type=type(exc).__name__, detail=str(exc))
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": "unexpected error", "trace_id": trace_id_var.get()},
    )


app.include_router(events_router.router)
app.include_router(stores_router.router)
app.include_router(health_router.router)


@app.get("/", tags=["ops"])
def root():
    return {
        "service": "store-intelligence",
        "version": "1.0.0",
        "endpoints": ["/health", "/events/ingest", "/stores/{id}/metrics",
                      "/stores/{id}/funnel", "/stores/{id}/heatmap", "/stores/{id}/anomalies",
                      "/dashboard", "/docs"],
    }


# Live web dashboard (Part E). Served from the same app so the pipeline -> API ->
# dashboard path is genuinely connected (not batch-rendered).
import os  # noqa: E402

_dash_dir = os.path.join(os.path.dirname(__file__), "..", "dashboard", "web")
if os.path.isdir(_dash_dir):
    app.mount("/dashboard", StaticFiles(directory=_dash_dir, html=True), name="dashboard")
