# Cambios

## 0.2.0 — 2026-12-12

- Nuevo comando `diff`: compara dos periodos por día y explica cada crecimiento
  (más corridas, corridas más caras o consulta nueva). Reglas SB101, SB102 y SB103.
- Nuevo formato `--format slack` en `scan` y `diff` (Block Kit, sin usuarios ni SQL).
- El demo incluye una segunda semana (`previous-week.ndjson`) para probar `diff`.
- La ventana se cuenta en días calendario UTC: los exports de días completos se comparan exacto.
- `log.event`: `level` pasa a ser solo posicional, para que un campo llamado `level` no choque.
- GitHub Action de ejemplo: corregido el alcance que faltaba en `scan`; agrega aviso a Slack.
- Código revisado con ruff y mypy; CI propio en `.github/workflows/ci.yml`.
- Compatible con snowflake-connector-python 5.x (probado con 5.4.0; antes solo <5).
- Guía de la primera prueba con cuenta real: `docs/prueba-con-cuenta-real.md`.
- Las consultas propias llevan `"team": "snowblame"`: su costo ya no aparece como gasto huérfano.
- Licencia MIT y metadatos listos para PyPI (`twine check` pasa).

## 0.1.0 — 2026-12-10

- Primera versión: `scan`, `suggest-rules`, `sql`, `pull` (dry-run por defecto) y `demo`.
- Atribución por QUERY_TAG, comentarios dbt/sqlcommenter y reglas TOML; dueño probable para el gasto huérfano.
- Reglas SB001–SB008. Salida JSON, NDJSON, SARIF, HTML y texto legible.
