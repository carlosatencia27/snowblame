"""Configuración validada. Precedencia: CLI > variables de entorno > snowblame.toml > defaults."""

from __future__ import annotations

import re
import tomllib
from fnmatch import translate
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
)

from snowblame.errors import SnowblameError

MATCH_KEYS = (
    "user",
    "role",
    "warehouse",
    "database",
    "schema",
    "app",
    "dbt_node",
    "dag_id",
    "query_tag",
)

# Créditos/hora de warehouses estándar Gen1. Se puede sobrescribir en [credits_per_hour].
CREDITS_PER_HOUR: dict[str, float] = {
    "XSMALL": 1,
    "SMALL": 2,
    "MEDIUM": 4,
    "LARGE": 8,
    "XLARGE": 16,
    "2XLARGE": 32,
    "3XLARGE": 64,
    "4XLARGE": 128,
    "5XLARGE": 256,
    "6XLARGE": 512,
}


def size_key(size: str) -> str:
    """'X-Small' -> 'XSMALL', '2X-Large' -> '2XLARGE'."""
    return re.sub(r"[^A-Z0-9]", "", size.upper())


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TeamRule(_Strict):
    """Asigna un equipo cuando TODAS las claves coinciden (globs; una lista significa O)."""

    team: str = Field(min_length=1)
    match: dict[str, str | list[str]] = Field(min_length=1)
    _compiled: list[tuple[str, list[re.Pattern[str]]]] = PrivateAttr(
        default_factory=list
    )

    @field_validator("team")
    @classmethod
    def _team(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("match")
    @classmethod
    def _keys(cls, value: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        unknown = sorted(set(value) - set(MATCH_KEYS))
        if unknown:
            raise ValueError(f"claves no válidas {unknown}; usa {list(MATCH_KEYS)}")
        return value

    def model_post_init(self, _context: Any) -> None:
        for key, globs in self.match.items():
            patterns = [globs] if isinstance(globs, str) else globs
            self._compiled.append(
                (key, [re.compile(translate(p.upper())) for p in patterns])
            )

    def matches(self, attributes: dict[str, str]) -> bool:
        return all(
            any(pattern.match(attributes.get(key, "").upper()) for pattern in patterns)
            for key, patterns in self._compiled
        )


class Thresholds(_Strict):
    """Umbrales para mantener bajo el ruido: nada por debajo de `min_credits` genera hallazgos."""

    min_credits: float = 1.0
    pruning_min_partitions: float = 1000
    pruning_ratio: float = 0.8
    spill_gib: float = 1.0
    failure_min: float = 3
    failure_ratio: float = 0.2
    chatty_per_day: float = 200
    idle_pct: float = 40.0


class Config(_Strict):
    warehouses: list[str] = []
    credit_price_usd: float | None = Field(default=None, gt=0)
    team_keys: list[str] = ["team", "owner", "squad", "team_name"]
    fail_on: list[str] = ["error"]
    disabled_rules: list[str] = []
    thresholds: Thresholds = Thresholds()
    credits_per_hour: dict[str, float] = {}
    teams: list[TeamRule] = []

    def rate(self, size: str) -> float | None:
        """Créditos por hora del tamaño dado, o None si es desconocido."""
        key = size_key(size)
        for name, value in self.credits_per_hour.items():
            if size_key(name) == key:
                return value
        return CREDITS_PER_HOUR.get(key)


def load_config(path: Path | None) -> Config:
    """Carga el TOML indicado, o `snowblame.toml` del directorio actual si existe."""
    if path is None:
        path = Path("snowblame.toml")
        if not path.is_file():
            return Config()
    try:
        return Config.model_validate(
            tomllib.loads(path.read_text(encoding="utf-8-sig"))
        )
    except FileNotFoundError as exc:
        raise SnowblameError(
            f"No existe el archivo de config: {path}", "Revisa --config."
        ) from exc
    except UnicodeDecodeError as exc:
        raise SnowblameError(
            f"{path} no está en UTF-8", "Guárdalo como UTF-8."
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise SnowblameError(
            f"TOML inválido en {path}: {exc}", "Corrige la sintaxis."
        ) from exc
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise SnowblameError(
            f"Config inválida en {path} -> {where}: {first['msg']}",
            "Mira snowblame.example.toml.",
        ) from exc
