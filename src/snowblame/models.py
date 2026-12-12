"""Tipos del dominio."""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

UNKNOWN = "UNKNOWN"

_OFFSET = re.compile(r"\s*([+-]\d{2}):?(\d{2})$")


def parse_time(value: Any) -> datetime | None:
    """Acepta epoch, ISO-8601 y los formatos que exporta Snowsight. Sin zona horaria = UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            pass
        text = _OFFSET.sub(r"\1:\2", text.replace("Z", "+00:00"))
        parsed = datetime.fromisoformat(text)
    return (
        parsed.astimezone(timezone.utc)
        if parsed.tzinfo
        else parsed.replace(tzinfo=timezone.utc)
    )


class QueryRow(BaseModel):
    """Una fila de QUERY_HISTORY, o un agregado de muchas (si trae `executions`)."""

    model_config = ConfigDict(extra="ignore")

    query_text: str
    user_name: str
    warehouse_name: str
    query_hash: str = ""
    role_name: str = ""
    warehouse_size: str = ""
    database_name: str = ""
    schema_name: str = ""
    query_tag: str = ""
    execution_status: str = ""
    executions: float = Field(1, ge=1, allow_inf_nan=False)
    failures: float | None = Field(None, ge=0, allow_inf_nan=False)
    execution_time: float = Field(0, ge=0, allow_inf_nan=False)
    credits: float | None = Field(None, ge=0, allow_inf_nan=False)
    failed_credits: float | None = Field(None, ge=0, allow_inf_nan=False)
    partitions_scanned: float = Field(0, ge=0, allow_inf_nan=False)
    partitions_total: float = Field(0, ge=0, allow_inf_nan=False)
    bytes_spilled_to_remote_storage: float = Field(0, ge=0, allow_inf_nan=False)
    first_seen: datetime | None = None
    last_seen: datetime | None = None

    @field_validator("first_seen", "last_seen", mode="before")
    @classmethod
    def _time(cls, value: Any) -> datetime | None:
        return parse_time(value)

    @property
    def failed(self) -> float:
        if self.failures is not None:
            return min(self.failures, self.executions)
        status = self.execution_status.lower()
        return self.executions if status and not status.startswith("success") else 0


@dataclass
class Group:
    """Todas las ejecuciones de una misma query (huella) atribuidas a un mismo equipo."""

    fingerprint: str
    team: str
    sql: str
    lint_sql: str
    query_hash: str = ""
    executions: float = 0
    failures: float = 0
    credits: float = 0
    credits_estimated: float = 0
    failed_credits: float = 0
    spill_bytes: float = 0
    partitions_scanned: float = 0
    partitions_total: float = 0
    sources: Counter = field(
        default_factory=Counter
    )  # fuente de atribución -> ejecuciones
    warehouses: defaultdict[str, float] = field(
        default_factory=lambda: defaultdict(float)
    )
    identities: defaultdict[tuple[str, str], float] = field(
        default_factory=lambda: defaultdict(float)
    )

    @property
    def scan_ratio(self) -> float:
        return (
            self.partitions_scanned / self.partitions_total
            if self.partitions_total
            else 0.0
        )

    @property
    def partitions_per_run(self) -> float:
        return self.partitions_total / self.executions if self.executions else 0.0


@dataclass(frozen=True)
class Suggestion:
    """Dueño probable de un gasto huérfano. Es una pista: nunca se suma al total del equipo."""

    team: str
    score: float
    evidence: tuple[str, ...]

    @property
    def confidence(self) -> str:
        return "high" if self.score >= 0.6 else "medium" if self.score >= 0.3 else "low"


@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: str  # error | warning | note
    message: str
    fix: str
    credits: float
    team: str = ""
    fingerprint: str = ""
    warehouse: str = ""


@dataclass
class WarehouseUsage:
    name: str
    credits: float = 0
    credits_estimated: float = 0
    metered: float | None = None


def mask_user(user: str) -> str:
    """Los correos se reemplazan por un alias estable; las cuentas de servicio se dejan igual."""
    if "@" not in user:
        return user
    return "user_" + hashlib.sha256(user.lower().encode()).hexdigest()[:8]
