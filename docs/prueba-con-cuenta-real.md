# Primera prueba con una cuenta real de Snowflake

snowblame ya está probado sin Snowflake: su SQL corre traducido en DuckDB y la conexión se simula.
Esta guía cubre lo único que falta, correrlo contra una cuenta real. Toma unos 20 minutos repartidos en dos
días, porque Snowflake tarda hasta 8 horas en atribuir créditos a cada consulta.

Costo esperado: unos pocos minutos de un warehouse X-Small. `pull` nunca puede pasar de `--max-credits`
(0.5 por defecto) y el dry-run te muestra el máximo antes de gastar nada.

## Día 1

### 1. Cuenta

Usa una cuenta donde tengas el rol `ACCOUNTADMIN`. Si no tienes una, Snowflake ofrece cuentas de prueba
gratuitas en su sitio. Crear la cuenta es un paso tuyo.

### 2. Warehouse y rol de solo lectura

En Snowsight, abre una hoja SQL y ejecuta esto como `ACCOUNTADMIN`. Cambia `TU_USUARIO`:

```sql
CREATE WAREHOUSE IF NOT EXISTS SNOWBLAME_XS
  WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE;

CREATE ROLE IF NOT EXISTS SNOWBLAME_READER;
GRANT USAGE ON WAREHOUSE SNOWBLAME_XS TO ROLE SNOWBLAME_READER;
GRANT DATABASE ROLE SNOWFLAKE.GOVERNANCE_VIEWER TO ROLE SNOWBLAME_READER;
GRANT DATABASE ROLE SNOWFLAKE.USAGE_VIEWER TO ROLE SNOWBLAME_READER;
GRANT ROLE SNOWBLAME_READER TO USER TU_USUARIO;

SELECT CURRENT_REGION();  -- anótalo: es el valor de --region (lo que va después del punto)
```

### 3. Actividad de prueba

En la misma hoja, ejecuta consultas con y sin dueño declarado. Si tu cuenta no tiene
`SNOWFLAKE_SAMPLE_DATA`, cambia la tabla por cualquiera tuya.

```sql
USE WAREHOUSE SNOWBLAME_XS;

ALTER SESSION SET QUERY_TAG = '{"team": "finance"}';
SELECT o_orderpriority, COUNT(*), SUM(o_totalprice)
FROM SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.ORDERS GROUP BY 1;

ALTER SESSION UNSET QUERY_TAG;
SELECT c_mktsegment, COUNT(*)
FROM SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.CUSTOMER
WHERE UPPER(c_mktsegment) = 'BUILDING' GROUP BY 1;
```

### 4. Perfil de conexión

El conector busca el archivo `connections.toml` así:

- en `%USERPROFILE%\.snowflake\connections.toml` si esa carpeta existe;
- si no, en `%USERPROFILE%\AppData\Local\snowflake\connections.toml` (Windows);
- o en la carpeta que indique la variable `SNOWFLAKE_HOME`.

Snowsight puede generarte el contenido (menú de tu usuario → *Connect a tool to Snowflake*). Agrega el rol y
el warehouse:

```toml
[prueba]
account = "TU_CUENTA"
user = "TU_USUARIO"
role = "SNOWBLAME_READER"
warehouse = "SNOWBLAME_XS"
authenticator = "SNOWFLAKE_JWT"          # par de claves: no guardas tu contraseña en el archivo
private_key_file = "C:/Users/TU_USUARIO/.snowflake/rsa_key.p8"
```

La autenticación por par de claves se configura una vez (guía oficial: *Key-pair authentication*). Si usas
contraseña, ese archivo pasa a ser secreto: que solo tu usuario pueda leerlo, y nunca lo subas a git.

## Día 2 (al menos 8 horas después)

### 5. Instalar con el conector

```powershell
py -m venv .venv
.venv\Scripts\pip install "./snowblame[snowflake]"
```

### 6. Dry-run: muestra el SQL y el costo máximo, no se conecta

Usa como `--end-date` el día de **mañana** (es exclusivo) y como `--start-date` el día del paso 3:

```powershell
.venv\Scripts\snowblame pull --profile prueba --region TU_REGION --warehouse SNOWBLAME_XS --run-warehouse SNOWBLAME_XS --start-date 2026-12-12 --end-date 2026-12-14
```

### 7. Ejecutar de verdad

El mismo comando con `--execute` al final. Pide confirmación y deja el resultado en `snowblame-export\`.

### 8. Analizar

```powershell
.venv\Scripts\snowblame scan snowblame-export --warehouse SNOWBLAME_XS --pretty
```

## Qué debe salir (esta es la prueba)

| Verifica | Esperado |
|---|---|
| `pull` en dry-run | `worst_case_credits` ≤ 0.5 y no pide contraseña |
| `pull --execute` | Termina con exit 0; si la región o el tamaño no coinciden, se detiene **antes** de consultar |
| `snowblame-export\queries.ndjson` | Las consultas del paso 3 sin valores literales (`'?'` en vez de `'BUILDING'`) |
| Créditos | `credits` con número (no vacío) en las consultas de más de ~100 ms |
| Equipos | La consulta con `QUERY_TAG` sale como `finance`; la otra como `UNKNOWN` |
| Costo real | En Snowsight → *Query History*, filtra por la etiqueta (Query Tag) que contiene `snowblame` y confirma que gastó menos que el máximo |

Si algo no coincide, guarda la salida (`--log-level debug`) y el `queries.ndjson`, y ábrelo como incidencia.
Esos archivos no traen valores de tus tablas, pero sí nombres de usuario y de tablas: revísalos antes de compartirlos.

## Limpieza (opcional)

```sql
DROP WAREHOUSE IF EXISTS SNOWBLAME_XS;
DROP ROLE IF EXISTS SNOWBLAME_READER;
```
