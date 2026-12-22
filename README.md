# snowblame

**`git blame` para tu factura de Snowflake:** qué equipo gasta cada crédito, quién es el dueño probable
del gasto que nadie reconoce, y qué consultas arreglar primero.

- **Offline:** analiza un CSV exportado de Snowsight. No necesita credenciales.
- **Solo lectura:** el único comando que se conecta (`pull`) solo acepta `SELECT`, y por defecto es un dry-run.
- **Para CI:** salida JSON / NDJSON / SARIF / HTML / Slack. Exit codes: `0` ok · `1` error · `2` hallazgos.

## Probar en 1 minuto (sin Snowflake)

Desde la carpeta que contiene `snowblame/`, en un entorno virtual:

```powershell
# Windows (PowerShell)
py -m venv .venv
.venv\Scripts\pip install ./snowblame
.venv\Scripts\snowblame demo --pretty
```

```bash
# Linux / macOS
python3 -m venv .venv && . .venv/bin/activate
pip install ./snowblame && snowblame demo --pretty
```

Con `pipx` o `uv` también funciona: `pipx install ./snowblame` o `uvx --from ./snowblame snowblame demo --pretty`.
El demo termina con código 2: significa "hay hallazgos", que es lo esperado.

> Aún **no** está publicado en PyPI. No ejecutes `pip install snowblame`: instalaría lo que alguien más
> registre con ese nombre.

## Usarlo con tus datos, sin credenciales

1. Genera el SQL:
   ```bash
   snowblame sql --warehouse BI_WH --start-date 2026-11-01 --end-date 2026-12-01 > export.sql
   ```
2. Pégalo en Snowsight, ejecútalo y descarga el resultado como `export.csv`.
3. Analiza:
   ```bash
   snowblame scan export.csv --warehouse BI_WH --pretty
   ```
4. Asigna dueños al gasto huérfano y repite:
   ```bash
   snowblame suggest-rules export.csv --warehouse BI_WH --out reglas.toml
   ```
   Confirma cada sugerencia con el equipo y copia las correctas a `snowblame.toml`.

Para detectar warehouses ociosos, exporta también `snowblame sql --kind metering ...` y pásalo con `--metering`.

## Usarlo conectado a Snowflake

```bash
pip install "./snowblame[snowflake]"
snowblame pull --profile prod --region AWS_US_EAST_1 \
  --warehouse BI_WH --run-warehouse ADMIN_XS_WH \
  --start-date 2026-11-01 --end-date 2026-12-01
```

Eso es un dry-run: muestra el SQL exacto y el peor costo posible, y no se conecta:

```json
{"mode": "dry-run", "run_warehouse_size": "XSMALL", "max_credits": 0.5, "worst_case_credits": 0.1833,
 "sql": {"queries": "WITH q AS ( SELECT ...", "metering": "SELECT ..."}}
```

Con `--execute` pide confirmación (`--yes` la omite), verifica que la región y el tamaño del warehouse sean
los declarados, y guarda `snowblame-export/*.ndjson`. Luego: `snowblame scan snowblame-export -w BI_WH`.

`--profile` es una conexión de `connections.toml`; snowblame nunca pide ni guarda claves.
Las consultas de snowblame llevan `QUERY_TAG` con `"team": "snowblame"`: en reportes posteriores su propio
costo aparece como el equipo `snowblame`, no como gasto huérfano.

**Primera vez con una cuenta real:** sigue [docs/prueba-con-cuenta-real.md](docs/prueba-con-cuenta-real.md).
Permisos mínimos para el rol:

```sql
GRANT DATABASE ROLE SNOWFLAKE.GOVERNANCE_VIEWER TO ROLE mi_rol;  -- QUERY_HISTORY, QUERY_ATTRIBUTION_HISTORY
GRANT DATABASE ROLE SNOWFLAKE.USAGE_VIEWER      TO ROLE mi_rol;  -- WAREHOUSE_METERING_HISTORY
```

## Comparar dos periodos

```bash
snowblame diff semana-pasada.csv esta-semana.csv --warehouse BI_WH --pretty
```

Compara créditos **por día** (así una semana y un mes son comparables) y explica el crecimiento:

```
SB102  UNKNOWN  46.94  +46.94 créditos frente al periodo base (+99.9%): corre más veces
SB102  ml       23.87  +23.87 créditos frente al periodo base (+66.7%): cada corrida cuesta más
```

Alerta si el gasto diario crece 20 % o más (`--max-increase-pct`) y al menos `min_credits`. Los días se deducen
de la primera y la última consulta; si hubo días sin actividad, indícalos con `--base-days` y `--new-days`.

## Avisar en Slack

`--format slack` (en `scan` y `diff`) genera el mensaje, sin usuarios ni SQL. snowblame nunca lo envía: lo haces tú.

```bash
snowblame diff base.csv nuevo.csv -w BI_WH --format slack --out slack.json
curl -H 'Content-Type: application/json' --data @slack.json "$SLACK_WEBHOOK_URL"
```

## Cómo decide de quién es cada consulta

1. `QUERY_TAG`, en JSON (`{"team": "ml"}`) o `team=ml;env=prod`.
2. Comentario en el SQL: JSON (dbt) o sqlcommenter (`/*team='ml'*/`).
3. Reglas `[[teams]]` de `snowblame.toml` (ver `snowblame.example.toml`). Gana la primera que coincide.
4. Si nada coincide: `UNKNOWN`. Puede aparecer un **dueño probable**, según: misma consulta (0.4), mismo
   usuario (0.3), mismas tablas (0.2), mismo rol (0.1). Es una pista: **nunca** se suma al total de ese equipo.

## Reglas

| ID | Severidad | Detecta |
|---|---|---|
| SB001 | error | Gasto sin equipo responsable |
| SB002 | warning | Full scan **medido** (≥ 80 % de ≥ 1000 particiones por ejecución) |
| SB003 | warning | Derrame a disco remoto ≥ 1 GiB |
| SB004 | warning | Filtro no sargable, solo si el pruning medido también es malo |
| SB005 | warning | Producto cartesiano implícito (`FROM a, b` sin condición) |
| SB006 | warning | Fallos repetidos que se pagan |
| SB007 | note | Consulta que corre ≥ 200 veces al día |
| SB008 | warning | Warehouse ocioso (necesita `--metering`) |
| SB101 | error | `diff`: un equipo gasta mucho más que antes |
| SB102 | warning | `diff`: una consulta gasta mucho más que antes, y por qué |
| SB103 | note | `diff`: consulta nueva y costosa |

Los umbrales se cambian en `[thresholds]`. Nada por debajo de `min_credits` (1 crédito) genera hallazgos:
**súbelo si tu cuenta es grande**. `--fail-on` acepta severidades mínimas e IDs: `--fail-on warning`, `--fail-on SB001,SB006`.

## Integraciones

- **GitHub Actions:** `examples/github-workflow.yml`.
- **Docker:** `docker build -t snowblame . && docker run --rm snowblame demo --pretty`
- **Airflow / Dagster / Prefect:** impórtalo. Es idempotente: reintentar es seguro.
  ```python
  from pathlib import Path
  from snowblame.config import load_config
  from snowblame.engine import analyze, build_report
  from snowblame.readers import QueryReader

  def blame_task(export: str, config: str) -> dict:
      settings = load_config(Path(config))
      report = build_report(analyze(QueryReader([Path(export)]), settings), settings)
      return report["totals"]  # pequeño: apto para XCom
  ```
- **Reglas propias:** publica un paquete con este entry point. La instancia debe tener `id`, `severity` y
  `check(ctx)`; `ctx` es un `snowblame.rules.RuleContext`.
  ```toml
  [project.entry-points."snowblame.rules"]
  mi_regla = "mi_paquete:mi_regla"   # mi_regla = MiRegla(), una instancia
  ```

Variables de entorno: `SNOWBLAME_CONFIG`, `_WAREHOUSES` (separados por espacio), `_FORMAT`, `_FAIL_ON`,
`_CREDIT_PRICE`, `_LOG_LEVEL`, `_AUDIT_LOG`.

## Privacidad

- Los valores literales del SQL se reemplazan por `?` en todos los reportes. Los comentarios se eliminan.
- `pull` los redacta **antes** de escribir a disco. El CSV que descargas a mano desde Snowsight, en cambio,
  trae el SQL original: trátalo como dato sensible.
- Los correos salen como alias (`user_1a2b3c4d`) salvo `--show-users`. Es un hash sin sal: evita la lectura
  casual, pero no es anonimización. `suggest-rules` sí muestra nombres reales, porque las reglas los necesitan.
- `QUERY_TAG` se conserva tal cual: no pongas datos personales ahí.

## Limitaciones conocidas

- Los créditos por consulta salen de `QUERY_ATTRIBUTION_HISTORY` (hasta 8 h de retraso; excluye tiempo ocioso
  y consultas de ~100 ms). Si faltan, se **estiman** por duración × tamaño Gen1, y se reporta aparte en
  `credits_estimated`. La estimación exagera si hay concurrencia.
- No cubre storage, serverless, tokens de IA ni Adaptive Warehouses.
- El export agrupa por hash, usuario, rol y tag: si la misma consulta trae comentarios distintos, se lee uno.
- Si en un periodo una consulta empieza a traer `QUERY_TAG`, `diff` verá crecer a su equipo y bajar `UNKNOWN`.
- El tope de costo de `pull` no incluye los segundos que el warehouse queda encendido hasta su auto-suspend.
- SB005 no ve un `JOIN b` sin `ON`: el parser lo iguala a un `CROSS JOIN` explícito.

## Desarrollo

```bash
pip install -e ".[dev]"
python -m pytest        # todas las pruebas, sin Snowflake
ruff check src tests && mypy src
python -m build && twine check dist/*
```

`make check` corre todo lo anterior. El CI (`.github/workflows/ci.yml`) lo repite en Linux y Windows con
Python 3.11 y 3.13.

## Publicar en PyPI

1. Crea una cuenta en pypi.org y un token de API **solo para este proyecto**.
2. Revisa que el nombre siga libre: `pip index versions snowblame` debe decir que no existe.
3. `python -m build` y luego `twine upload dist/*` (pide el token; no lo guardes en archivos).
4. Desde ese momento sí funciona `pip install snowblame`, y el aviso de arriba ya no aplica.

---

**Created By: Carlos Atencia**
