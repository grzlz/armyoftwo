# Delta electoral por sección (INE, diputaciones federales)

Pipeline para ver **cómo cambió el voto entre dos elecciones federales en cada sección electoral** de
México, de cara a la intermedia de 2027. Descarga los resultados del INE por código, los guarda en una
base **SQLite** y genera un tablero HTML. Compara por defecto 2021 → 2024 (diputaciones de mayoría
relativa, mismas coaliciones) y acepta 2018.

Sobre esos datos, un **asesor de campaña** da consejo mecánico (reglas fijas, sin IA) para cualquier
partido o bloque, y un **registro de gasto publicitario** mide si el gasto movió el voto donde se invirtió.

**Sobre el nivel "clave electoral":** el INE no publica resultados por clave de elector (el voto es
secreto). El nivel más fino es la **sección electoral** (entidad de 2 dígitos + sección de 4, p. ej.
`09-0123`), y debajo de ella la casilla. Los agregados están por sección; el detalle por casilla o acta
queda en las tablas `crudo_<año>` cuando la fuente lo trae.

## Flujo

```
fetch_ine.py ──► data/raw/<año>/*.zip ──► build_delta.py ──► data/elecciones.sqlite ──┬─► servidor.py      (tablero interactivo, asesor y gasto)
 (API SICEE)                                                   tablas + vistas SQL       ├─► asesor.py        (lo mismo por línea de comandos)
                                                                                         └─► make_dashboard.py (copia HTML de solo lectura)
```

```
pip install pandas
python fetch_ine.py                 # descarga 2021 y 2024 del SICEE
python build_delta.py               # carga a SQLite y muestra el resumen nacional
python servidor.py                  # abre http://127.0.0.1:8000: tablero, asesor y registro de gasto
python make_dashboard.py            # copia autocontenida para compartir
python tests/test_pipeline.py       # prueba de punta a punta sin red (API simulado, datos sintéticos)
python tests/test_asesor.py         # prueba del asesor, del gasto y de la medición de impacto
```

## 1. Descarga programática del INE (`fetch_ine.py`)

La fuente por defecto es el **SICEE** (Sistema de Consulta de la Estadística de las Elecciones,
sicee.ine.mx), con resultados federales de 1991 a 2024. El sitio es una app web que primero pide la
lista de archivos a un API JSON y luego baja ZIP estáticos. El script hace lo mismo:

```
POST https://sicee-api.ine.mx/api/v1/local/downloads/getCargosElecciones   {"tipo": "FEDERALES_", "anio": 2024}
GET  https://sicee.ine.mx/ACTASSICEEN2024/download/FEDERALES_2024/<ruta_zip>
```

Cada ZIP trae CSV por entidad (`_ENT`), distrito (`_DIS`), municipio (`_MUN`), sección (`_SEC`) y
casilla (`_CAS`). El INE no documenta este API; los endpoints salen del propio sitio y de
[ManuelCadena/inteligencia-electoral-mexico](https://github.com/ManuelCadena/inteligencia-electoral-mexico)
(`scripts/download_sicee.py`). Si cambian, pásalos con `--api` y `--descarga`.

```
python fetch_ine.py --years 2018 2021 2024
python fetch_ine.py --years 2024 --listar              # qué archivos ofrece el INE ese año
python fetch_ine.py --years 2024 --cargo PRESIDENCIA   # otro cargo (por defecto DIPUTACIONES_FED_MR)
python fetch_ine.py --fuente computos --years 2024     # respaldo: página "Base de datos" de computos2024.ine.mx
python fetch_ine.py --url https://.../archivo.zip --year 2024
```

Las descargas quedan en `data/raw/<año>/` y se anotan en `data/raw/descargas.csv` (URL, sha256, fecha).
Reintenta errores de red con espera de 2, 4, 8 y 16 s, valida que el ZIP sea legible y no vuelve a bajar
lo que ya existe (salvo `--force`). También puedes bajar los ZIP en el navegador y dejarlos en
`data/raw/<año>/`.

## 2. Carga a SQLite (`build_delta.py`)

```
python build_delta.py                              # carga 2021 y 2024, resume 2021 -> 2024
python build_delta.py --base 2018 --target 2021    # agrega 2018 a la misma base
python build_delta.py --file 2024=/ruta/DIP_FED_2024.csv --force
python build_delta.py --csv                        # además exporta las vistas a data/processed/*.csv
```

Acepta los CSV del SICEE por sección (preferido) o por casilla, y los de Cómputos Distritales por acta
(`DIP_FED_2024.csv`, `Diputaciones.csv`). Si en `data/raw` hay varios para un año, usa sección > acta >
casilla. Descomprime ZIP (incluso anidados), detecta encabezado, delimitador y codificación, reconoce las
columnas de partido y coalición por nombre y avisa de las que no reconoce. En cómputos descarta las actas
de representación proporcional de casillas especiales para no duplicar votos.

La base acumula años. Una corrida omite un año ya cargado con el mismo archivo (mismo sha256), así que
volver a correrla es barato. La base va en `.gitignore` por tamaño; los ZIP del INE la regeneran.

### Esquema

| tabla | contenido |
|---|---|
| `fuentes` | un renglón por año: archivo, sha256, URL de origen, formato, filas leídas e incluidas |
| `entidades` | catálogo de las 32 entidades |
| `bloques` | bloques de cada año y sus partidos |
| `columnas_partido` | cada columna de partido o combinación del archivo y el bloque al que suma |
| `crudo_<año>` | el archivo del INE tal cual (columnas normalizadas) + `INCLUIDA` (1 si entra al agregado) |
| `secciones` | por año y sección: distrito, casillas, lista nominal, votos, nulos, no registrados, independientes, participación, `dif_cuadre` |
| `votos_seccion` | votos por año, sección y columna de partido o combinación (formato largo) |
| `bloques_seccion` | votos y porcentaje por año, sección y bloque |
| `partidos_seccion` | votos y porcentaje por año, sección y partido; cada combinación de coalición se reparte en partes iguales entre sus partidos (el INE da además el residuo entero al partido con más votos) |
| `cuadre_entidad` | votos y lista nominal cargados contra el total oficial por entidad del mismo paquete del SICEE; la carga avisa si una entidad difiere más de 0.5 % |
| `gasto_publicidad` | gasto registrado: partido o bloque, elección, nivel (entidad, distrito, municipio o sección), monto, canal, fechas |
| `asesoria_seccion`, `asesoria_distrito` | se crean con `asesor.py consejo --guardar`: la asesoría completa de un actor para consultar con SQL |

| vista | contenido (cualquier par de años cargados, `anio_base < anio_objetivo`) |
|---|---|
| `delta_seccion` | porcentaje de cada bloque en ambos años y `d_pp` por sección |
| `delta_participacion` | lista nominal, votos y participación en ambos años por sección |
| `resumen_entidad`, `resumen_distrito`, `resumen_nacional` | lo mismo ponderado por votos, más participación |

`dif_cuadre` es total de votos menos bloques, nulos y no registrados. Debe ser 0; si no, falta mapear una
columna de partido (revisa `columnas_partido` y el aviso de columnas ignoradas).

### Consultas de ejemplo

```sql
-- Secciones de Nuevo León donde Morena y aliados más crecieron de 2021 a 2024
SELECT clave, distrito_objetivo, pct_base, pct_objetivo, d_pp, total_objetivo
FROM delta_seccion
WHERE anio_base = 2021 AND anio_objetivo = 2024 AND bloque = 'MORENA_ALIADOS'
  AND entidad_id = 19 AND total_base >= 100
ORDER BY d_pp DESC LIMIT 20;

-- Distritos donde cayó la participación
SELECT entidad, distrito_objetivo, part_base, part_objetivo, d_participacion
FROM resumen_distrito
WHERE anio_base = 2021 AND anio_objetivo = 2024 AND bloque = 'MC'
ORDER BY d_participacion LIMIT 15;

-- Secciones que existen en un año y no en el otro (reseccionamiento)
SELECT s.anio, s.clave FROM secciones s
WHERE NOT EXISTS (SELECT 1 FROM secciones t WHERE t.clave = s.clave AND t.anio <> s.anio);

-- Detalle por casilla de una sección (fuente de cómputos o SICEE _CAS)
SELECT * FROM crudo_2024 WHERE SECCION = 123 AND INCLUIDA = 1;
```

```
sqlite3 data/elecciones.sqlite
```

## 3. Tablero (`servidor.py` y `make_dashboard.py`)

`python servidor.py` sirve el tablero en http://127.0.0.1:8000. Es la forma de trabajo: el asesor se
recalcula al cambiar partido, parámetros, entidad o distrito, y el gasto que registras se guarda en la
base. Solo escucha en la propia computadora y rechaza peticiones con otro Host u Origin, así que ninguna
página externa puede leer ni escribir tu base desde el navegador.

`python make_dashboard.py [--base 2021 --target 2024]` escribe `out/delta_secciones.html`, una copia
autocontenida para compartir. Trae el asesor con parámetros por omisión (nacional y por entidad, para
cada partido y bloque) y el gasto con su impacto al momento de generarla, sin formulario.

Contenido: filtros por entidad, distrito, bloque, mínimo de votos y búsqueda de sección; KPIs ponderados;
asesor de campaña; registro de gasto e impacto; histograma del cambio por sección; barras divergentes
por entidad o distrito; dispersión año base contra objetivo; tablas de mayores ganancias y pérdidas.

## 4. Asesor de campaña (`asesor.py`)

Consejo mecánico para un partido o bloque: reglas fijas sobre margen, tendencia y participación, con los
umbrales a la vista. Las mismas cifras dan siempre el mismo consejo; cambia cuando cambian los datos, el
actor, el ámbito o los parámetros. El texto se arma con plantillas a partir de los números.

```
python asesor.py actores                                      # bloque:MORENA_ALIADOS, partido:MC, ...
python asesor.py consejo --actor bloque:MORENA_ALIADOS
python asesor.py consejo --actor partido:MC --entidad 19 --distrito 5 --alfa 0.3
python asesor.py consejo --actor bloque:PAN_PRI_PRD --guardar     # escribe asesoria_seccion y asesoria_distrito
```

**Distrito** (la unidad que gana el escaño de mayoría relativa). La proyección para la siguiente elección es
el porcentaje actual más `alfa` veces el cambio entre las dos elecciones. El rival es el otro actor del mismo
tipo con mayor porcentaje proyectado en el distrito, así que en una contienda de tres el margen se mide contra
quien iría adelante; con `alfa` = 0 es el más votado hoy.

| clase | margen proyectado contra el rival |
|---|---|
| Segura | mayor que `lejano` (10 pp) |
| Favorable | entre `volado` (3 pp) y `lejano` |
| Volado | dentro de ±`volado` |
| Alcanzable | atrás entre `volado` y `lejano` |
| Lejana | atrás más de `lejano` |

**Sección**, contra el rival de su distrito:

| segmento | regla | palancas |
|---|---|---|
| Bastión | margen proyectado ≥ `competida` (10 pp) | Mantener; Movilizar si la participación está `brecha` (5 pp) o más bajo la mediana estatal |
| Bastión en erosión | margen proyectado ≥ `competida` y cae `tendencia` (3 pp) o más; o adelante hoy pero proyectado atrás por `competida` o más | Defender |
| Competida (al alza, a la baja) | margen proyectado dentro de ±`competida` | Persuadir; Defender si va adelante y cae |
| Avance en terreno rival | atrás por `competida` o más pero sube `tendencia` o más | Persuadir |
| Terreno rival | atrás por `competida` o más sin tendencia a favor | Sin inversión |

**Presupuesto sugerido.** Cada sección vale `peso del distrito × votos que su palanca puede mover`:

* `peso del distrito` = max(0, 1 − |margen proyectado| / `ancho`) con `ancho` = 15 pp: 1 en un empate, 0 lejos de él.
* `votos movibles` = votos × (|cambio propio| + |cambio del rival|) / 2: el voto que ya se movió entre elecciones. Cuenta para Persuadir y Defender.
* `votos de movilización` = lista nominal × brecha de participación × margen actual: votos netos si la participación subiera a la mediana estatal con votantes nuevos que votan igual que los actuales. Cuenta para Movilizar.
* Mantener y Sin inversión valen 0. El % sugerido es proporcional a la prioridad dentro del ámbito.

Con un partido, el rival es el otro partido con más votos aunque sea aliado; para la disputa por distrito en
coalición conviene usar el bloque. La proyección es una regla, no un pronóstico: 2021 fue intermedia y 2024
presidencial, y `alfa` decide cuánto de ese cambio se supone que persiste.

## 5. Gasto publicitario e impacto

Registra dónde se invierte desde el tablero (`servidor.py`) o por línea de comandos:

```
python asesor.py gasto agregar --actor partido:MC --anio 2027 --nivel distrito --entidad 19 --distrito 5 \
    --monto 250000 --canal Meta --inicio 2027-04-01 --fin 2027-05-31
python asesor.py gasto importar gasto.csv     # columnas: actor, anio_eleccion, nivel, entidad_id, distrito,
                                              # municipio_id, seccion, monto, canal, inicio, fin, nota
python asesor.py gasto listar
python asesor.py impacto --actor partido:MC --anio 2027
```

El nivel puede ser entidad, distrito, municipio (clave INE, cuando la fuente la trae, como el SICEE) o
sección. Cada registro se reparte entre sus secciones en proporción a la lista nominal.

**Cómo se mide**, cuando ya están cargados los resultados de la elección del gasto (año Y) y la anterior (B):

1. Para cada sección con gasto: cambio = % de Y − % de B del actor.
2. Contrafactual: el cambio promedio, ponderado por votos, de las secciones **sin gasto de la misma
   entidad** con % de B a ±`banda` (5 pp). Así se descuentan el viento estatal y el nivel de partida.
3. Efecto = promedio ponderado de (cambio − contrafactual). También se calcula para la participación.
4. Votos netos = votos × efecto; costo por voto = monto / votos netos.
5. Prueba de placebo: se repite el cálculo 200 veces con secciones sin gasto elegidas al azar (mismo número
   por entidad). El p-valor es la proporción de placebos con un efecto igual o mayor. Con p ≤ 0.05 el
   efecto difícilmente es ruido; arriba de 0.15 no se distingue de él.
6. Por registro (dónde funcionó y dónde no) y por intensidad de gasto por elector, cuando hay montos distintos.

Si la elección del gasto aún no está cargada (2027), el estado es **pendiente**: se reporta la línea base de
las secciones con gasto y cómo se reparte tu gasto entre los segmentos del asesor contra la asignación
sugerida. Al cargar 2027 con `build_delta.py`, el mismo registro se mide solo.

**Límites.** Es una comparación observacional. Si el gasto se dirigió a donde ya se esperaba crecer, el
efecto sale inflado; los controles de la misma entidad y nivel similar reducen ese sesgo, no lo eliminan.
No capta el efecto que se derrama a secciones vecinas, y la segmentación de las plataformas digitales no
coincide con los límites de sección. Una sola sección es demasiado ruidosa para concluir algo; un distrito
completo suele bastar. Las pruebas (`tests/test_asesor.py`) inyectan un efecto conocido de +8 pp y verifican
que el estimador lo recupera con p ≤ 0.05, y que un gasto sin efecto no sale significativo.

## Bloques

Definidos en `BLOQUES` dentro de `build_delta.py`. Una columna de coalición se asigna al bloque que
contiene a **todos** sus partidos, así el bloque suma votos individuales más todas sus combinaciones.

| año | bloques |
|---|---|
| 2021 y 2024 | Morena + PT + PVEM · PAN + PRI + PRD · MC · Otros (PES, RSP, FXM, independientes) |
| 2018 | Morena + PT + PES · PRI + PVEM + NA · PAN + PRD + MC |

Solo se comparan bloques con la misma composición en ambos años (vista `bloques_comparables`). Entre
2018 y 2021 eso deja solo participación y "Otros"; los porcentajes de cada año sí quedan en
`bloques_seccion`. Para otro año, agrega su entrada a `BLOQUES`.

## Decisiones de método

* El porcentaje de un bloque es sobre el **total de votos** de la sección (incluye nulos y no
  registrados), igual que el "porcentaje" de los reportes del INE.
* Participación = total de votos / lista nominal.
* Las secciones creadas o suprimidas por el INE entre elecciones quedan fuera de los deltas.
* Los distritos cambiaron con la redistritación de 2023; los resúmenes por distrito usan los del año
  objetivo.

## Requisitos

Python 3.10+ y `pandas`. SQLite viene con Python.
