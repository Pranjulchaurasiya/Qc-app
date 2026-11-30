"""Logging for the API and the agent service.

- LOG_LEVEL (default INFO) and LOG_FORMAT ("text" for people, "json" for log collectors such as Loki / ELK /
  CloudWatch: one JSON object per line).
- Every request gets an id (taken from an incoming X-Request-ID or generated), returned in the X-Request-ID
  response header and written on its log line with method, path, status and duration - so a user's error report
  can be matched to the exact log line.
"""
import contextvars
import json
import logging
import sys
from datetime import datetime, timezone

from app.core.config import settings

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_FIELDS = ("method", "path", "status", "duration_ms", "client")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname, "logger": record.name, "msg": record.getMessage(),
               "request_id": request_id.get()}
        out.update({k: getattr(record, k) for k in _FIELDS if hasattr(record, k)})
        if record.exc_info:
            out["error"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.request_id = request_id.get()
        return super().format(record)


def setup_logging() -> None:
    """Configure the app's loggers once (`qc.*`); uvicorn keeps its own access log."""
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(TextFormatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"))
    root = logging.getLogger("qc")
    root.handlers[:] = [handler]
    root.setLevel(settings.log_level.upper())
    root.propagate = False
