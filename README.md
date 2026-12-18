# bvc-renta-fija

Librería Python para extraer datos de **renta fija** de la Bolsa de Valores de Colombia (BVC) y generar reportes HTML visuales.

## Segmentos

- Deuda pública — segmento público
- Deuda pública — segmento privado
- Deuda corporativa

## Características

- Consulta por fecha única o rango
- Búsqueda e historial por nemotécnico
- Columnas derivadas: **Prefijo** (6 caracteres), **Familia**, **Bucket de vencimiento**
- **Reporte HTML** con gráficos (Chart.js): volumen por familia, vencimiento, prefijos (CDTBBO, CDTBCB…) y emisores
- Cache local en Parquet

## Instalación

```bash
pip install -e ".[cache]"
playwright install chromium
```

## Uso rápido — datos

```python
from bvc_renta_fija import BVCRentaFija

with BVCRentaFija(headless=True, cache_dir="./cache") as client:
    df = client.get_deuda_publica_segmento_publico(fecha="2025-10-15")
    df = client.get_todo(fecha_inicio="2025-10-01", fecha_fin="2025-10-15")
    hist = client.get_historial_nemotecnico(
        nemotecnico="TFIT08031127",
        fecha_inicio="2025-09-01",
        fecha_fin="2025-10-15",
    )
```

## Uso rápido — reporte HTML

```python
from bvc_renta_fija import generar_reporte_html

path = generar_reporte_html(fecha="2025-10-15", output_path="reporte.html")
print("Reporte en:", path)
```

## Columnas base (BVC)

| Nemotécnico | Emisor | Clase de título | Fecha de vencimiento | Cantidad | Volúmenes |

## Columnas derivadas (`enriquecer`)

| Prefijo | Familia | Bucket_vencimiento | Volumen_num | Cantidad_num |

- **Prefijo**: primeros 6 caracteres del nemotécnico (`CDTBBO`, `CDTBCB`, `TFIT08`…)
- **Familia**: TES Tasa Fija, TES UVR, TIDIS, CDT, Bonos, TDA, Otros
- **Bucket**: < 1 año | 1–3 | 3–5 | 5–10 | > 10 años

## Ficha facial y operaciones de un título

La librería también puede abrir la ficha de una emisión y consultar las operaciones **Contado** desde el endpoint de mercado que usa el propio frontend oficial de BVC. Playwright se utiliza para iniciar la sesión pública del sitio y obtener los encabezados temporales requeridos; las filas se normalizan desde la respuesta JSON, no se reconstruyen a partir de datos sintéticos. En la BVC, un nemotécnico puede corresponder a varias emisiones y vencimientos; para seleccionar una emisión concreta, pase `slug_url` con la URL exacta del detalle cuando esté disponible.

```python
from bvc_renta_fija import BVCRentaFija

with BVCRentaFija(headless=True) as client:
    # Use el símbolo correcto: CDTBB080 (con cero) no es el ticker CDTBBO80 (con O).
    ficha = client.get_detalle_titulo("CDTBBO80", segmento="deuda_corporativa")
    ops = client.get_operaciones_titulo("CDTBBO80", fecha="2026-10-22", segmento="deuda_corporativa")
    print(ficha)
    print(ops)
```

`get_operaciones_titulo` devuelve las columnas `Hora`, `Rueda`, `Precio`, `Tasa`, `Cantidad`, `Volúmenes` y `Procedencia`, además de `Nemotecnico`, `Fecha`, `Segmento` y `Fuente_datos`. Solo se extraen filas que devuelve la API oficial en `data.tab.contado`; no se inventan operaciones si la BVC no devuelve movimientos. Si el sitio bloquea la sesión, no genera el encabezado temporal requerido o la API rechaza la consulta, se genera un error explícito en vez de devolver una tabla vacía que parezca un día sin operaciones.

`get_operaciones_dia(fecha=..., max_titulos=20)` ofrece una consolidación acotada por los primeros títulos únicos del listado. Para evitar carga innecesaria sobre la BVC, ajuste `max_titulos`; para una extracción exhaustiva, primero hay que confirmar límites de uso y disponibilidad de los datos de cada modalidad.

**Importante sobre la validación:** se comprobó en una sesión del sitio oficial que el endpoint devuelve tres operaciones para `TFIT16300632` el 22 de octubre de 2026 (10:46, 10:50 y 11:42). Los valores de mercado se leen en tiempo de ejecución desde la respuesta de BVC; el caso se usa en pruebas de integración, no como dato hardcodeado de producción. Algunos entornos automatizados pueden recibir un 403 de CloudFront al abrir el sitio, lo que es una restricción de acceso del entorno y no una respuesta de mercado vacía.

## Reporte corporativo: índice y operaciones

El reporte corporativo incluye una gráfica de volumen por Índice (por ejemplo FS, IPC e IB1), una columna Índice en el listado y un filtro construido a partir de los tipos de operación que devuelve la API oficial. La sección de operaciones deja visible el estado de extracción y el número de filas recuperadas; si falla la consulta, muestra el error en lugar de presentar el fallo silenciosamente como si no hubiera movimientos.

El selector del listado de BVC (por ejemplo Contado secundario) no es lo mismo que las categorías de operaciones de una emisión. La tabla de operaciones filtra por las categorías reales retornadas por el detalle BVC, como Contado, Repo o TTV.


### Consulta de operaciones (0.3.6)

```python
with BVCRentaFija() as bvc:
    todas = bvc.get_operaciones(fecha="2026-10-26")
    nemo = bvc.get_operaciones(fecha="2026-10-26", nemotecnico="CDTBOCS0V", segmento="deuda_corporativa")
    repos = bvc.get_operaciones(fecha="2026-10-26", tipo_operacion="Repo")
    print(nemo.attrs["diagnostics"])
```

Sin límite predeterminado de emisiones. `max_titulos` limita por segmento y se declara en el diagnóstico. `permitir_parcial=True` permite recuperar filas verificadas cuando una parte de la extracción falla; por defecto se lanza una excepción. La columna adicional `Identificador_emision` conserva el identificador consultado (para deuda pública, el símbolo del listado). `Cantidad` conserva el dato original sin asumir unidades ni moneda. El HTML permite filtrar por tipo y buscar NEMO/emisión. Los reportes de rango consultan cada día hábil aproximado del intervalo; los errores se identifican en el diagnóstico.

El listado verificado se obtiene del JSON oficial lvl-2, no de la tabla HTML que puede mostrar un subconjunto de tipos de negociación. Se conservan `Identificador_emision` y `Tipo_negociacion` tal como los publica la fuente; la periodicidad conserva el código original de BVC. Los identificadores se consultan una vez por emisión sin perder el formato exacto del origen.


**Disponibilidad por segmento:** la integración histórica de 2026-10-26 verificó las operaciones corporativas y las de deuda pública segmento público. Para el segmento privado D2D, el listado oficial registró cantidad y volumen cero en 39 referencias, mientras el endpoint de detalle respondió HTTP 417 (`FIXED-RENT-7`). Un fallo de origen nunca se interpreta como ausencia confirmada de operaciones. Las consultas de todo el mercado son estrictas; `permitir_parcial=True` recupera los segmentos disponibles con diagnóstico explícito, sin afirmar cobertura total. Consulte el workflow de aceptación en GitHub para el estado real de cada segmento.

### Informe institucional Frontera Eficiente

```python
from bvc_renta_fija import BVCRentaFija
from bvc_renta_fija.market_reports import generar_reporte_operaciones_dia
with BVCRentaFija() as bvc:
    generar_reporte_operaciones_dia(bvc, fecha="2026-10-26", segmento="deuda_corporativa", unidad_volumen="COP")
```

HTML autónomo, logo original v2.1 integrado, impresión PDF y exportación CSV. Véase [especificación](docs/reportes_mercado.md).


### Curvas TES y TCO de negociación (0.3.7)

El informe de deuda pública, segmento público, incorpora tres gráficas independientes: TFIT (COP), TUVT (UVR) y TCO. Para cada emisión exacta se calcula la tasa promedio ponderada por volumen **solo de contado**, sumando tasa BVC por volumen y dividiendo por el volumen elegible. El plazo se calcula en días reales / 365,25 a partir de la fecha de negociación. No se mezclan tasas reales y nominales, ni simultáneas, repos o TTV. Las referencias sin operaciones se conservan en la tabla sin tasa imputada. Una referencia con tasas faltantes en operaciones de volumen positivo, volumen inválido o vencimiento no utilizable no se dibuja. El volumen listado y el detalle se concilian por referencia. Una sola observación se presenta como punto, no como curva ajustada. Son rendimientos de negociación observados, no curvas cero cupón ni valoraciones o cierres oficiales. Los importes mantienen la unidad publicada por BVC; especifique COP solo cuando corresponda.

~~~python
from bvc_renta_fija import BVCRentaFija, generar_reporte_cierres_tes

with BVCRentaFija() as bvc:
    generar_reporte_cierres_tes(bvc, fecha="2026-10-26", unidad_volumen="COP")
~~~

El mismo módulo expone calcular_curvas_tes(listado, operaciones, fecha=..., diagnostico=...) para obtener un DataFrame reutilizable con las tasas, plazos, volúmenes, número de operaciones y estado de calidad por emisión. La ausencia de fecha en la función de reporte usa el día actual de Bogotá.

### Tasas de primario CDT conciliadas

```python
from bvc_renta_fija import conciliar_tasas_cdt

conciliadas = conciliar_tasas_cdt(listado, operaciones)
# Tasa: original BVC; Tasa_negociacion: publicada o facial conciliada
# Fuente_tasa y Mercado_conciliado identifican el método aplicado.
```

El listado y las operaciones deben corresponder a la misma sesión y segmento corporativo. La función no modifica los datos de entrada ni imputa tasas de financiación o TES. El informe diario aplica este control automáticamente. Véase [metodología](docs/reportes_mercado.md#conciliación-de-tasa-primaria-cdt).

`conciliar_financiacion(listado, operaciones, fecha='2026-12-11', segmento='deuda_corporativa')` devuelve el resumen por emisión de simultáneas/TTV con puntas, volumen de salida, regreso y estado. El reporte usa solo la salida conciliada; nunca divide el volumen bruto entre dos.


## Extracción eficiente (v0.4.0)

- Las emisiones con cantidad y volumen explícitamente iguales a cero en todas sus filas del listado BVC se verifican sin consultar el detalle. Una cifra ausente, inválida o distinta de cero exige consulta individual. La cobertura se refiere al listado de la fecha/segmento y momento de consulta, no a una garantía de cierre oficial.
- `emisiones_consultadas` incluye emisiones verificadas en el listado; `emisiones_red`, `emisiones_cache` y `emisiones_omitidas_cero` separan las modalidades. `identificadores_cero_verificado` conserva trazabilidad. No se inventan tasas ni puntas.
- Caché histórica en memoria por cliente (sin reutilización de fecha actual ni simultáneas incompletas); `reuse_historical=False` fuerza consultas frescas al usar `cache_dir=None`. La espera de tabla de financiación predeterminada es 8 s en corporativa y 30 s en deuda pública para proteger la cobertura. `funding_timeout` permite configurar ambos segmentos.
