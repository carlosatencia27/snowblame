"""Lectura de exports (CSV/TSV/NDJSON/JSON/Parquet, con o sin .gz) en streaming."""

from __future__ import annotations

import csv
import gzip
import io
import json
from pathlib import Path
from typing import Any, Iterator

from pydantic import ValidationError

from snowblame.errors import SnowblameError
from snowblame.models import QueryRow

csv.field_size_limit(2**31 - 1)  # QUERY_TEXT llega a 100K caracteres

_ALIASES = {
    "query_parameterized_hash": "query_hash",
    "credits_attributed_compute": "credits",
    "start_time": "first_seen",
}
_REQUIRED = ("query_text", "user_name", "warehouse_name")
_EXPORT_HINT = "Genera el export correcto con `snowblame sql --help`."


def _open_text(path: Path) -> io.TextIOWrapper:
    raw: Any = gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb")
    head = raw.read(2)
    raw.seek(0)
    # PowerShell 5.1 guarda las redirecciones (>) como UTF-16.
    encoding = "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return io.TextIOWrapper(raw, encoding=encoding, newline="")


def _parquet(path: Path) -> Iterator[dict[str, Any]]:
    try:
        import duckdb
    except ImportError as exc:
        raise SnowblameError(
            "Leer Parquet requiere DuckDB",
            "Instálalo en el mismo entorno: pip install duckdb",
        ) from exc
    with duckdb.connect() as con:
        cursor = con.execute("SELECT * FROM read_parquet(?)", [str(path)])
        names = [col[0] for col in cursor.description]
        while batch := cursor.fetchmany(5000):
            for values in batch:
                yield dict(zip(names, values))


def _text_records(path: Path, kind: str) -> Iterator[dict[str, Any]]:
    with _open_text(path) as handle:
        if kind in (".csv", ".tsv"):
            yield from csv.DictReader(handle, delimiter="\t" if kind == ".tsv" else ",")
        elif kind in (".ndjson", ".jsonl"):
            for line in handle:
                if line.strip():
                    yield json.loads(line)
        else:
            data = json.load(handle)
            yield from (
                data["data"] if isinstance(data, dict) and "data" in data else data
            )


def iter_records(path: Path) -> Iterator[dict[str, Any]]:
    """Devuelve dicts con claves en minúsculas y sin valores vacíos."""
    if not path.is_file():
        raise SnowblameError(
            f"No existe el archivo: {path}",
            "Revisa la ruta, o prueba `snowblame demo`.",
        )
    kind = Path(path.stem).suffix if path.suffix == ".gz" else path.suffix
    kind = kind.lower()
    if kind not in (".csv", ".tsv", ".ndjson", ".jsonl", ".json", ".parquet"):
        raise SnowblameError(
            f"Formato no soportado: {path.name}",
            "Usa .csv, .tsv, .ndjson, .json o .parquet (también .gz).",
        )
    try:
        for record in (
            _parquet(path) if kind == ".parquet" else _text_records(path, kind)
        ):
            clean: dict[str, Any] = {}
            for key, value in record.items():
                if key is None or value is None or value == "":
                    continue
                name = key.strip().lower()
                clean[_ALIASES.get(name, name)] = value
            yield clean
    except UnicodeDecodeError as exc:
        raise SnowblameError(
            f"{path.name} no está en UTF-8", "Vuelve a exportarlo como UTF-8."
        ) from exc
    except json.JSONDecodeError as exc:
        # exc.msg solo describe el error; el contenido de la línea no se imprime.
        raise SnowblameError(
            f"JSON inválido en {path.name}: {exc.msg}", _EXPORT_HINT
        ) from exc


class QueryReader:
    """Itera filas válidas y cuenta las descartadas, para que nunca pasen en silencio."""

    def __init__(self, paths: list[Path]) -> None:
        self.paths = paths
        self.read = 0
        self.invalid = 0
        self.invalid_fields: set[str] = set()

    def __iter__(self) -> Iterator[QueryRow]:
        for path in self.paths:
            for index, record in enumerate(iter_records(path)):
                if index == 0:
                    self._check_columns(path, record)
                self.read += 1
                if "last_seen" not in record and "first_seen" in record:
                    record["last_seen"] = record["first_seen"]
                try:
                    row = QueryRow.model_validate(record)
                except ValidationError as exc:
                    self.invalid += 1
                    self.invalid_fields.update(
                        str(err["loc"][0]) for err in exc.errors() if err["loc"]
                    )
                    continue
                yield row

    @staticmethod
    def _check_columns(path: Path, record: dict[str, Any]) -> None:
        missing = [name for name in _REQUIRED if name not in record]
        if missing:
            raise SnowblameError(
                f"{path.name} no trae las columnas: {', '.join(missing)}", _EXPORT_HINT
            )


def read_metering(path: Path) -> dict[str, float]:
    """Créditos facturados por warehouse (export de WAREHOUSE_METERING_HISTORY)."""
    totals: dict[str, float] = {}
    for record in iter_records(path):
        try:
            name = str(record["warehouse_name"]).upper()
            totals[name] = totals.get(name, 0.0) + float(record["credits_used_compute"])
        except (KeyError, ValueError) as exc:
            raise SnowblameError(
                f"{path.name} debe traer warehouse_name y credits_used_compute",
                _EXPORT_HINT,
            ) from exc
    return totals
