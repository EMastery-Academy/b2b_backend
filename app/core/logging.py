import json
import logging
from datetime import UTC, datetime
from typing import Any

from app.core.config import get_settings
from app.core.request_context import request_trace
from app.core.telemetry import current_trace_ids


class TraceContextFilter(logging.Filter):
    """Stamp every record with the active trace/span ids and the request id.

    Grafana links a log line to its trace through ``trace_id`` (Loki derived field), and
    ``request_id`` ties every line of one request together even when tracing is off.
    Values passed explicitly through ``extra=`` win.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "trace_id", None) is None:
            trace_id, span_id = current_trace_ids()
            if trace_id is not None:
                record.trace_id = trace_id
                record.span_id = span_id
        if getattr(record, "request_id", None) is None:
            current = request_trace.get()
            if current is not None:
                record.request_id = current.request_id
        return True


class JsonFormatter(logging.Formatter):
    RESERVED = {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self.RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging() -> None:
    settings = get_settings()
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    handler = logging.StreamHandler()
    handler.addFilter(TraceContextFilter())
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    root_logger.addHandler(handler)
    root_logger.setLevel(settings.log_level.upper())
