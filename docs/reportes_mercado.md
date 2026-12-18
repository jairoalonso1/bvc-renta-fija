# Frontera Eficiente | Estándar funcional de reportes de renta fija
**Versión de diseño 1.0 · 11 de diciembre de 2026**

## A. Especificación funcional

**Objetivo:** producir un informe reproducible de las operaciones de una fecha de negociación, por segmento o nemotécnico, a partir de la BVC, sin límites implícitos y sin confundir ausencia de operaciones con error técnico. El reporte es un producto de Frontera Eficiente, independiente de los informes usados como referencia.

### Productos y alcance

| Producto | Primera entrega | Fuente y restricciones |
|---|---|---|
| Operaciones concertadas | HTML autocontenido, imprimible, CSV de detalle; los tres segmentos según disponibilidad del cliente | BVC lvl-2 (listado por emisión y tipo) y lvl-3 (detalle por emisión). |
| Operaciones por NEMO | Mismo informe filtrado, conserva el identificador exacto | Se filtra también el listado; no se compara contra los totales del mercado. |
| TES — actividad observada | Estadística por referencia, rueda, procedencia, TCO/COP/UVR según código; tasas observadas cuando existen | BVC; no representa por sí sola el cierre SEN ni una valoración oficial. |
| Cierres TES de referencia | Especificado, pendiente de proveedores y validación | SEN, registros MT identificados y valoración autorizada; maestro de títulos y UVR para cálculos de riesgo. |

### Diseño editorial

1. Encabezado Frontera Eficiente, fecha solicitada, segmento, filtros y fuente; distinguir sesión histórica de intradía (hoy), sin etiquetar como cierre oficial.
2. Calidad: estado de extracción, emisiones identificadas/consultadas, errores, filas capturadas y reconciliación entre listado y operaciones por tipo. Cobertura técnica no equivale a conciliación económica.
3. Panel de contado: valor negociado según listado y según detalle; número de operaciones y emisiones con datos. Mostrar primario y secundario del listado, no inferirlos del NEMO, rueda o procedencia. Mostrar por separado financiación (simultáneas/repos/TTV), sin sumarla al contado como si fuera volumen económico único.
4. Distribuciones por índice, plazo remanente (0–365 días; >365–1,5 años; >1,5–2; >2–5; >5–10; >10), emisor y tipo de negociación. Top de captación primaria basado en listado. Añadir actividad intradía y dispersión de tasas observadas de contado por índice en futuras extensiones; no confundir con curvas de valoración.
5. Detalle íntegro: fecha, hora, rueda, procedencia, tipo, mercado cuando inequívoco, NEMO, emisión exacta, emisor, vencimiento, índice, periodicidad, tasa facial, tasa negociada, precio, cantidad y volumen. Búsqueda y filtros; descarga de filas filtradas; impresión completa. No eliminar operaciones idénticas solo por parecer duplicadas.
6. Complementos condicionados: clasificación sectorial y rating con fuente/fecha; margen IPC/IBR o TIR equivalente solo si la semántica y convención de tasa están verificadas; spreads contra TES y valoración PIP/Precia solo con datos autorizados, curva comparable y fecha de corte. Indicadores IPC, IBR y UVR requieren fuente oficial y fecha de vigencia.

### Contrato de datos y conciliación

- Entrada: `listado` y `operaciones` como DataFrames, `fecha`, `segmento`, NEMO opcional, `diagnostico` de cobertura. Unión por `Identificador_emision` exacto, no por NEMO corto. Atributos discordantes se dejan vacíos y se advierten. El listado tiene varias filas por emisión/tipo; no se multiplica el detalle mediante un join muchos-a-muchos.
- `Cantidad` y `Volúmenes` son campos originales distintos. La unidad del volumen se declara; para este ejemplo corporativo se presenta en millones COP como convención de presentación. No sumar cantidades con unidades diferentes (COP, UVR, USD, EUR) ni inferir moneda a partir de un texto incompleto. No llamar cantidad nominal si no está documentado. No rellenar tasas ausentes con cero. Conservar unidades originales en detalle.
- El agregado de contado de lvl-2 y lvl-3 se compara por grupo; diferencia = detalle − listado, con tolerancia absoluta de 1 unidad de volumen. El listado no es un sustituto del detalle. Las simultáneas pueden tener registros con distinta base de conteo; no dividir por dos ni deduplicar automáticamente. Marcar diferencia como no conciliada.
- Mercado primario/secundario: los totales salen de `Tipo_negociacion` del listado; una operación de contado solo recibe etiqueta si la emisión tiene exactamente una clasificación de contado inequívoca en el listado. Si tiene ambas, mostrar «No determinado», salvo la reconciliación exacta de CDT descrita al final; no distribuir por proporción.
- Estado: `ok` exige diagnóstico de alcance consistente (encontradas = consultadas; sin fallos, sin límite; filas = detalle); `sin_operaciones` válido con diagnóstico y cero filas. `parcial`, `limitado`, `error` o no verificado se muestran destacados. Por defecto se rechaza un informe final sin cobertura verificada; `permitir_parcial=True` permite borrador marcado.
- Las tasas se presentan tal como vienen de BVC (puntos porcentuales cuando esa unidad ha sido validada). Estadísticas de tasas solo entre valores comparables, nunca mezclar real UVR con nominal COP o IBR/IPC de semántica desconocida. Apertura/cierre observados se definen por orden de hora, con empate marcado si hay valores diferentes a la misma hora; no son cierre oficial.

### Cierres TES: segunda familia, especificación

Referencia: el PDF de cierres muestra tres curvas (TCO, COP y UVR), cambio diario en pbs y, en COP/UVR, cupón, duración Macaulay y DV01. También separa registros MT y cierres SEN con apertura, cierre, mínimo, promedio, máximo y nominal; incorpora bonos externos USD/EUR. Su nota indica que utiliza cierre SEN y tasa promedio MT; si no hay observación, usa valoración. En Frontera se exige que cada punto indique fuente y método (`SEN`, `MT`, `valoración`), y que no se asimile procedencia BVC «Registro» a MT o «Transaccional» a SEN sin documentación. No se publicará una curva oficial sin esas fuentes.

Contrato futuro: `referencia`, `familia`, `moneda`, `vencimiento`, `cupón`, `fecha_corte`, `tir_pct`, `fuente`, `metodo`, `tir_previa_pct`, `nominal`, `unidad_nominal`, `precio_limpio`, `precio_sucio`, `duracion_macaulay`, `dv01`, `base_dv01`, `valor_uvr`. Cambio pbs = 100 × (TIR actual en puntos porcentuales − TIR previa en puntos porcentuales). Comparar la misma referencia y metodología en la sesión hábil previa; si falta, nulo. Duración = Σ(t × VP flujo)/precio sucio; DV01 por revalorización simétrica ±1 pb, sobre nominal/base y moneda declarados; requiere cronograma, liquidación, convención y conversión UVR cuando aplique. Spreads: 100 × (TIR comparable − TES interpolado linealmente por días a vencimiento), sin extrapolar; no aplicar a márgenes no comparables.

## B. Arquitectura e interfaz

```text
bvc_renta_fija/
  client.py                  # existente: extracción, identidad y diagnóstico
  report.py                  # existente: mantener compatibilidad
  market_reports.py          # nueva capa: validación, analítica, HTML autocontenido
  market_template.py         # CSS/JS y presentación sin dependencias de red
  # futuro: tes_closes.py     # proveedor SEN/MT/valoración, maestro y cálculo de riesgo
  # futuro: reference_data.py # ratings, sector, IPC, IBR, UVR
 tests/test_market_reports.py
 docs/reportes_mercado.md
 examples/reporte_mercado.py
```

`ReportBuilder.operaciones_diarias(listado, operaciones, fecha=..., segmento=..., output_html=..., diagnostico=..., nemotecnico=None, permitir_parcial=False, unidad_volumen='COP')` es determinista respecto a datos y parámetros (excepto metadato de generación). `generar_reporte_operaciones_dia(cliente, fecha=None, segmento=..., nemotecnico=None, output_html=...)` orquesta la API pública sin duplicar scraping. `fecha=None` usa America/Bogota. No llama servicios externos desde el renderizador. La capa antigua se conserva sin cambios. PDF: imprimir desde el HTML, no requiere instalar navegador adicional para crear el HTML. El módulo de cierres oficial permanece fuera del alcance de esta entrega; el informe de actividad TES es una extensión planificada.

### Criterios de aceptación

- Datos reales de una sesión archivada, con 168 emisiones consultadas/168, 379 filas corporativas y 0 errores; validar no sumar las dos bases de simultáneas, reconciliar contado y separar fuentes de agregados.
- Fecha y segmento coherentes, rechazo por defecto de errores o cobertura desconocida; prueba de NEMO, de identidad exacta y de clasificación ambigua; valores nulos y cero no se confunden.
- HTML autónomo sin CDN ni scripts de terceros, escape de valores de fuente, filtros, CSV y paginación visual mediante scroll; impresión de todas las filas. Pruebas de ejecución y verificación visual.
- Nuevos productos no bloquean ni modifican la rama de corrección 0.3.6. No publicar en PyPI hasta integrar y validar el extractor en vivo. El ejemplo histórico no prueba datos del 10 de diciembre.

### Referencias funcionales suministradas

- Informe Deuda Privada Davivienda 10.12.2026, p. 1: KPIs y matrices por índice, mercado, vencimientos, sector/rating y captación; pp. 2–5: detalle primario/secundario, tasas/márgenes y spreads; pp. 4–5: PIP/Precia y notas metodológicas.
- Estadísticas de Cierres TES, pp. 1–3: TCO/COP/UVR; p. 4: MT vs SEN; p. 5: externos USD/EUR. Referencias de requisitos, no fuente numérica del HTML ni reproducción de identidad visual.
- Datos del prototipo: evidencia de GitHub Actions run 48781915267, artifact 16522129629 (deuda corporativa, 2026-10-26), commit fe34259652fbcb43ec51e182e1b024bf8dbd2a28.


### Identidad corporativa
Manual H1-BRD-005 v2.1 (2026-11-23). Lockup corporativo original de Frontera Eficiente del kit oficial, sin redibujo. Azul Noche #0B1F3B, Cobalto #1D63ED, Esmeralda #0FA968, neutros pizarra y Fondo Hielo #F8FAFC. Encabezado institucional, tipografías Plus Jakarta Sans / Inter / JetBrains Mono (alternativas locales si no están instaladas), impresión A4 horizontal. No se inventa una submarca ni se distribuyen tipografías. El activo gráfico queda incluido en el wheel y se embebe como data URI para uso offline.


### Curvas TES y TCO de negociación (0.3.7)

El informe de deuda pública, segmento público, incorpora tres gráficas independientes: TFIT (COP), TUVT (UVR) y TCO. Para cada emisión exacta se calcula la tasa promedio ponderada por volumen **solo de contado**, sumando tasa BVC por volumen y dividiendo por el volumen elegible. El plazo se calcula en días reales / 365,25 a partir de la fecha de negociación. No se mezclan tasas reales y nominales, ni simultáneas, repos o TTV. Las referencias sin operaciones se conservan en la tabla sin tasa imputada. Una referencia con tasas faltantes en operaciones de volumen positivo, volumen inválido o vencimiento no utilizable no se dibuja. El volumen listado y el detalle se concilian por referencia. Una sola observación se presenta como punto, no como curva ajustada. Son rendimientos de negociación observados, no curvas cero cupón ni valoraciones o cierres oficiales. Los importes mantienen la unidad publicada por BVC; especifique COP solo cuando corresponda.

~~~python
from bvc_renta_fija import BVCRentaFija, generar_reporte_cierres_tes

with BVCRentaFija() as bvc:
    generar_reporte_cierres_tes(bvc, fecha="2026-10-26", unidad_volumen="COP")
~~~

El mismo módulo expone calcular_curvas_tes(listado, operaciones, fecha=..., diagnostico=...) para obtener un DataFrame reutilizable con las tasas, plazos, volúmenes, número de operaciones y estado de calidad por emisión. La ausencia de fecha en la función de reporte usa el día actual de Bogotá.


### Formato numérico (0.3.8)
La cinta de operaciones usa separador de miles punto y decimal coma, sin redondear la precisión original. La exportación CSV conserva números sin agrupadores de miles y con coma decimal (delimitador punto y coma); los valores ausentes se exportan vacíos. Las tasas y montos no se modifican en el motor de cálculos.

### Conciliación de tasa primaria CDT

`conciliar_tasas_cdt(listado, operaciones)` conserva la columna cruda `Tasa`, y añade `Tasa_negociacion`, `Fuente_tasa` y `Mercado_conciliado`. En contado corporativo CDT, una operación sin tasa publicada, precio 100 y cantidad igual al volumen es candidata a primario. Solo se usa la tasa facial si, por fecha e identificador exacto, la suma de cantidad y volumen de las candidatas coincide exactamente con el listado primario y la del resto (con tasas publicadas) coincide con el secundario. La tasa facial debe ser única y numérica; no se convierte a EA/TIR. Los secundarios a la par con tasa publicada se mantienen. Si falta evidencia, no se imputa. Financiación, deuda pública y `Tasa` original no se modifican. El reporte incluye las tres tasas y su procedencia; las curvas TES siguen usando exclusivamente la tasa BVC original.

### Conciliación de financiación

`conciliar_financiacion(listado, operaciones, fecha=..., segmento=...)` separa puntas de salida y regreso de simultáneas y TTV sin borrar filas originales. Agrupa por fecha, emisión (en deuda pública se reconoce únicamente el sufijo de financiación observado y rueda cuando está codificada) y tipo; empareja por hora, rueda, precio, cantidad y procedencia, conservando multiplicidad. Exige dos puntas por par, el doble de la cantidad listada y una selección de una punta por par que reproduzca el volumen listado exactamente. Prueba el orden de origen y, si no cuadra, una única inversión; si no hay evidencia suficiente, no publica volumen inicial conciliado. No equivale a identificar inequívocamente cada contrato, ni deduce tasa de financiación, plazo o TIR de valores de giro. La cinta conserva las dos puntas; la conciliación resume el volumen de salida y las notas muestran ambas puntas. Repo no se infiere sin prueba de fuente.
