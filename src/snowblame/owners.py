"""El 'blame': quién es dueño de cada query, y quién *probablemente* lo es cuando nadie lo declaró."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Callable, Iterable

from snowblame.config import Config
from snowblame.models import UNKNOWN, Group, QueryRow, Suggestion
from snowblame.sqltext import comment_metadata, tag_metadata

# Peso de cada pista. No se normaliza: con una sola pista el puntaje es bajo a propósito.
_WEIGHTS = {"same_query": 0.4, "same_user": 0.3, "same_tables": 0.2, "same_role": 0.1}
_MIN_SCORE = 0.15

Identity = tuple[str, str]  # (user, role)


class OwnerResolver:
    """Solo hechos declarados: QUERY_TAG, luego comentario SQL, luego reglas del TOML."""

    def __init__(self, config: Config) -> None:
        self._rules = config.teams
        self._keys = [key.lower() for key in config.team_keys]
        self._cache: dict[tuple[str, ...], tuple[str, str]] = {}

    def resolve(self, row: QueryRow) -> tuple[str, str]:
        """Devuelve (equipo, fuente)."""
        tag = tag_metadata(row.query_tag)
        comment = comment_metadata(row.query_text)
        for source, meta in (("query_tag", tag), ("sql_comment", comment)):
            team = next(
                (
                    meta[k].strip().lower()
                    for k in self._keys
                    if meta.get(k, "").strip()
                ),
                "",
            )
            if team:
                return team, source

        meta = {**comment, **tag}
        attributes = {
            "user": row.user_name,
            "role": row.role_name,
            "warehouse": row.warehouse_name,
            "database": row.database_name,
            "schema": row.schema_name,
            "query_tag": row.query_tag,
            "app": meta.get("app", ""),
            "dbt_node": meta.get("node_id", ""),
            "dag_id": meta.get("dag_id", ""),
        }
        cache_key = tuple(attributes.values())
        if cache_key not in self._cache:
            self._cache[cache_key] = next(
                (
                    (rule.team, f"rule[{i}]")
                    for i, rule in enumerate(self._rules)
                    if rule.matches(attributes)
                ),
                (UNKNOWN, "none"),
            )
        return self._cache[cache_key]


def suggest_owners(
    groups: Iterable[Group], tables_of: Callable[[Group], frozenset[str]]
) -> dict[Identity, Suggestion]:
    """Para cada identidad huérfana (user, role), infiere el equipo probable.

    Compara lo que corre esa identidad con lo que corren los equipos ya identificados:
    misma query, mismo usuario, mismas tablas, mismo rol.
    """
    groups = list(groups)
    by_query: dict[str, Counter] = defaultdict(Counter)
    by_user: dict[str, Counter] = defaultdict(Counter)
    by_role: dict[str, Counter] = defaultdict(Counter)
    by_table: dict[str, Counter] = defaultdict(Counter)
    orphans: dict[Identity, list[tuple[Group, float]]] = defaultdict(list)
    for group in groups:
        if group.team == UNKNOWN:
            for identity, credits in group.identities.items():
                orphans[identity].append((group, credits))
            continue
        by_query[group.fingerprint][group.team] += 1
        for user, role in group.identities:
            by_user[user][group.team] += 1
            by_role[role][group.team] += 1
        for table in tables_of(group):
            by_table[table][group.team] += 1

    suggestions: dict[Identity, Suggestion] = {}
    for (user, role), owned in orphans.items():
        signals = {
            "same_user": _share(by_user[user]) if user else {},
            "same_role": _share(by_role[role]) if role else {},
            "same_query": _weighted(owned, lambda g: _share(by_query[g.fingerprint])),
            "same_tables": _weighted(
                owned, lambda g: _mean([_share(by_table[t]) for t in tables_of(g)])
            ),
        }
        scores: defaultdict[str, float] = defaultdict(float)
        evidence: dict[str, list[str]] = defaultdict(list)
        for signal, shares in signals.items():
            for team, share in shares.items():
                scores[team] += _WEIGHTS[signal] * share
                if share >= 0.5:
                    evidence[team].append(signal)
        if not scores:
            continue
        team, score = min(scores.items(), key=lambda item: (-item[1], item[0]))
        if score >= _MIN_SCORE:
            suggestions[user, role] = Suggestion(
                team, round(score, 2), tuple(sorted(evidence[team]))
            )
    return suggestions


def suggestion_for(
    group: Group, suggestions: dict[Identity, Suggestion]
) -> Suggestion | None:
    """La sugerencia de la identidad que más créditos gasta dentro del grupo."""
    if group.team != UNKNOWN:
        return None
    for identity, _ in sorted(
        group.identities.items(), key=lambda item: (-item[1], item[0])
    ):
        if identity in suggestions:
            return suggestions[identity]
    return None


def _share(counter: Counter) -> dict[str, float]:
    total = sum(counter.values())
    return {team: value / total for team, value in counter.items()} if total else {}


def _weighted(
    owned: list[tuple[Group, float]], shares_of: Callable[[Group], dict[str, float]]
) -> dict[str, float]:
    """Promedio ponderado por créditos; lo que no tiene pista cuenta como cero."""
    total = sum(credits for _, credits in owned)
    result: defaultdict[str, float] = defaultdict(float)
    for group, credits in owned:
        weight = credits / total if total else 1 / len(owned)
        for team, share in shares_of(group).items():
            result[team] += weight * share
    return dict(result)


def _mean(items: list[dict[str, float]]) -> dict[str, float]:
    result: defaultdict[str, float] = defaultdict(float)
    for item in items:
        for team, share in item.items():
            result[team] += share / len(items)
    return dict(result)
