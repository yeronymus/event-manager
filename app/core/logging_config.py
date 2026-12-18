from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import sys
from typing import Iterator, Optional

request_id_var: ContextVar[Optional[str]] = ContextVar("request_id_var", default=None)
tenant_chat_id_var: ContextVar[Optional[int]] = ContextVar("tenant_chat_id_var", default=None)


@contextmanager
def tenant_log_context(chat_id: Optional[int]) -> Iterator[None]:
    """Sets `tenant_chat_id_var` for outbound bot DM attribution and restores previous state."""
    if chat_id is None:
        yield
        return
    token = tenant_chat_id_var.set(int(chat_id))
    try:
        yield
    finally:
        tenant_chat_id_var.reset(token)


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSON log formatter for Cloud-Native aggregation (Loki / ELK)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = request_id_var.get()
        if req_id:
            payload["request_id"] = req_id
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(log_format: str = "text", level: int = logging.INFO) -> None:
    """Configures root logger with either structured JSON or human-readable stdout format."""
    handler = logging.StreamHandler(sys.stdout)
    if str(log_format or "").lower() == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)
