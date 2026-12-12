"""Tratamiento de texto SQL: redacción de literales, huella digital y metadatos de dueño.

Se usa un tokenizador propio (no sqlglot) porque debe funcionar también con SQL truncado a 100K
caracteres o con sintaxis que ningún parser entiende. Ante la duda, redacta de más.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable
from urllib.parse import unquote

# Los `\Z` cubren tokens sin cerrar: sin ellos, un texto truncado filtraría el literal final.
_TOKEN = re.compile(
    r"""
    (?P<line>(?:--|//)[^\n]*)
  | (?P<block>/\*.*?(?:\*/|\Z))
  | (?P<dollar>\$\$.*?(?:\$\$|\Z))
  | (?P<string>'(?:[^'\\]|\\(?:.|\Z)|'')*(?:'|\Z))
  | (?P<ident>"(?:[^"]|"")*(?:"|\Z))
  | (?P<word>(?:[^\W\d]|\$)[\w$]*)
  | (?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<space>\s+)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)
_LONG_DIGITS = re.compile(r"\d{6,}")
_PLACEHOLDER_LIST = re.compile(r"\(\s*\?(?:\s*,\s*\?)*\s*\)")
_REPEATED_ROWS = re.compile(r"\(\?\)(?:\s*,\s*\(\?\))+")
_SQLCOMMENTER = re.compile(r"([\w.\-]+)\s*=\s*'([^']*)'")
_KEY_VALUE = re.compile(r"^\s*([\w.\-]+)\s*[=:]\s*([^;,=]+?)\s*$")

# Únicas claves que sobreviven cuando `pull` guarda el SQL en disco.
OWNER_KEYS = ("app", "dag_id", "node_id", "owner", "squad", "team", "team_name")


def _ident(token: str) -> str:
    closed = len(token) > 1 and token.endswith('"')
    return token if closed else '"?"'


def redact(sql: str) -> str:
    """Quita comentarios y valores literales, dejando SQL parseable."""
    out: list[str] = []
    for match in _TOKEN.finditer(sql):
        kind, token = match.lastgroup, match.group()
        if kind in ("line", "block"):
            out.append(" ")
        elif kind == "string":
            # El comodín inicial se conserva: delata un LIKE no sargable y no expone el valor.
            out.append("'%?'" if token.startswith("'%") else "'?'")
        elif kind == "dollar":
            out.append("'?'")
        elif kind == "number":
            out.append("0")
        elif kind == "ident":
            out.append(_ident(token))
        else:
            out.append(token)
    return "".join(out).strip()


def normalize(sql: str) -> str:
    """Forma canónica para mostrar y agrupar: sin literales, sin comentarios, en minúsculas."""
    out: list[str] = []
    for match in _TOKEN.finditer(sql):
        kind, token = match.lastgroup, match.group()
        if kind in ("line", "block", "space"):
            out.append(" ")
        elif kind == "string":
            out.append("'%?'" if token.startswith("'%") else "?")
        elif kind in ("dollar", "number"):
            out.append("?")
        elif kind == "ident":
            out.append(_ident(token))
        elif kind == "word":
            # tmp_20261210 y tmp_20261211 son la misma query.
            out.append(_LONG_DIGITS.sub("#", token.lower()))
        else:
            out.append(token)
    text = re.sub(r"\s+", " ", "".join(out)).strip().rstrip("; ")
    text = _PLACEHOLDER_LIST.sub("(?)", text)
    return _REPEATED_ROWS.sub("(?)", text)


def fingerprint(normalized: str) -> str:
    return hashlib.sha256(normalized.encode()).hexdigest()[:12]


def _flatten(raw: dict) -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, dict):  # p. ej. node_meta: {owner: ...} de dbt
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, (str, int)):
                    flat.setdefault(str(sub_key).lower(), str(sub_value))
        elif isinstance(value, (str, int)):
            flat[str(key).lower()] = str(value)
    return flat


def _json_object(text: str) -> dict[str, str] | None:
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    return _flatten(raw) if isinstance(raw, dict) else None


def tag_metadata(query_tag: str) -> dict[str, str]:
    """Interpreta QUERY_TAG como JSON o como `clave=valor;clave=valor`."""
    tag = query_tag.strip()
    if not tag:
        return {}
    as_json = _json_object(tag)
    if as_json is not None:
        return as_json
    pairs = [_KEY_VALUE.match(part) for part in re.split(r"[;,]", tag)]
    if all(pairs):
        return {m.group(1).lower(): m.group(2) for m in pairs if m}
    return {}


def comment_metadata(sql: str) -> dict[str, str]:
    """Extrae metadatos de comentarios de bloque: JSON (dbt) o sqlcommenter (Airflow, ORMs)."""
    if "/*" not in sql:
        return {}
    meta: dict[str, str] = {}
    for match in _TOKEN.finditer(sql):
        if match.lastgroup != "block":
            continue
        body = match.group().removeprefix("/*").removesuffix("*/").strip()
        found = _json_object(body)
        if found is None:
            found = {k.lower(): unquote(v) for k, v in _SQLCOMMENTER.findall(body)}
        for key, value in found.items():
            meta.setdefault(key, value)
    return meta


def redact_for_storage(sql: str, team_keys: Iterable[str] = ()) -> str:
    """Versión segura para escribir a disco: SQL redactado + solo los metadatos de dueño."""
    allowed = {*OWNER_KEYS, *(k.lower() for k in team_keys)}
    keep = {
        k: v
        for k, v in sorted(comment_metadata(sql).items())
        if k in allowed and "*/" not in v
    }
    prefix = f"/* {json.dumps(keep, ensure_ascii=False)} */ " if keep else ""
    return prefix + redact(sql)
