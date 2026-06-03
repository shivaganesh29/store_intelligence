"""Structured (JSON) request logging.

Every request emits one JSON line with the fields an on-call engineer needs:
trace_id, store_id, endpoint, latency_ms, status_code, and event_count for
ingest. JSON-per-line so it drops straight into Loki/CloudWatch/ELK.
"""
from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")
_extra_var: ContextVar[dict] = ContextVar("_extra", default={})


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "trace_id": trace_id_var.get(),
        }
        if isinstance(getattr(record, "extra_fields", None), dict):
            payload.update(record.extra_fields)
        return json.dumps(payload)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


log = logging.getLogger("store_intelligence")


def log_event(level: int, msg: str, **fields) -> None:
    log.log(level, msg, extra={"extra_fields": fields})


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        trace_id = request.headers.get("x-trace-id") or uuid.uuid4().hex[:12]
        trace_id_var.set(trace_id)
        _extra_var.set({})
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["x-trace-id"] = trace_id
            return response
        finally:
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            store_id = request.path_params.get("store_id") if hasattr(request, "path_params") else None
            fields = {
                "trace_id": trace_id,
                "endpoint": request.url.path,
                "method": request.method,
                "store_id": store_id,
                "latency_ms": latency_ms,
                "status_code": status_code,
            }
            fields.update(_extra_var.get())  # e.g. event_count set by the ingest route
            log_event(logging.INFO, "request", **fields)


def set_log_field(**fields) -> None:
    """Let a route contribute fields (event_count, store_id) to the access log."""
    cur = dict(_extra_var.get())
    cur.update(fields)
    _extra_var.set(cur)
