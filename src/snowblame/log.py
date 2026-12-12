"""Logging estructurado (una línea JSON por evento) a stderr y, opcional, a un archivo de auditoría."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_logger = logging.getLogger("snowblame")

# sqlglot escribe fragmentos del SQL original en sus warnings: eso filtraría literales (PII).
logging.getLogger("sqlglot").setLevel(logging.CRITICAL + 1)


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(
                timespec="seconds"
            ),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
        }
        payload.update(getattr(record, "fields", {}))
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup(level: str = "info", audit_log: Path | None = None) -> None:
    """Configura los handlers. Llamarlo dos veces no duplica líneas."""
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        if isinstance(handler, logging.FileHandler):
            handler.close()
    _logger.propagate = False
    _logger.setLevel(logging.DEBUG)

    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(level.upper())
    stderr.setFormatter(_JsonFormatter())
    _logger.addHandler(stderr)

    if audit_log is not None:
        audit_log.parent.mkdir(parents=True, exist_ok=True)
        audit = logging.FileHandler(audit_log, encoding="utf-8")
        audit.setLevel(logging.INFO)
        audit.setFormatter(_JsonFormatter())
        _logger.addHandler(audit)


def event(name: str, level: int = logging.INFO, /, **fields: Any) -> None:
    """Registra un evento. NUNCA pasar SQL crudo ni valores de columnas en `fields`."""
    _logger.log(level, name, extra={"fields": fields})
