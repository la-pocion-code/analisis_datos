# CLAUDE.md — Proyecto BI La Poción (analisis_datos)

Guía para Claude Code. Repo de scripts ETL/BI del analista de datos de La Poción.
Documentación extendida y roadmap del DW: `docs/ARQUITECTURA_DW.md`.

## Qué es este repo
- Cron en **Railway** que carga el **Data Warehouse** (`Odoo → PostgreSQL marts`) **cada 15 min**.
- Más scripts de BI manual (Excel, Google Drive, correo) en `classes/` y notebooks.
- ⭐ **DIRECCIÓN DEL PROYECTO: los tableros pasan de Power BI a la INTRANET** (app interna de la
  compañía) presentados como **HTML dinámico** (ECharts, consultando la BD en vivo). Power BI es
  fuente **transitoria**, no destino: lo nuevo se hace para la intranet y **la lógica de negocio baja
  al SQL** (lo que era medida DAX o paso de Power Query pasa a vistas/MV/columnas del hecho, porque la
  intranet solo hace `SELECT`). Ver `docs/dashboards_intranet.md`.
- Idioma del proyecto y de la comunicación: **español**.

## Componente principal: el cron del DW
- Entrypoint: **`run_dw.py`**. Disparado por Railway Cron (`railway.toml` → **`*/15 * * * *`**).
  Mismo comando en `Procfile` (worker: `python run_dw.py`).
- **Reparto LIGERO/COMPLETO** (el coste de una corrida es casi todo FIJO, no proporcional al delta):
  - tick **:00** → corrida **COMPLETA**: catálogos + dims + kits + nombre comercial + hecho + **todos
    los pasos de cierre** (reversos, puentes NC/ND, categoría, PUC) + refresco de MV.
  - ticks **:15/:30/:45** → **ligera**: dimensiones por `write_date` + `cargar_hecho` + MV
    (`etl_dw_marts.main(..., cierre=False)`, o `--sin-cierre` a mano).
  - ⚠ En los ticks ligeros las líneas nuevas quedan **sin `categoria`, sin `es_reverso` y sin puente
    NC/ND** hasta el cierre de la hora. Es el precio de la frescura.
- **rebuild** del año actual los días 3 y 24 a las 03h, **solo en el tick :00** (`MINUTO_CIERRE`).
  ⚠ Sin esa guarda, `hour==3` se cumplía en :00/:15/:30/:45 → 4 rebuilds solapados, cada uno con un
  DELETE del año. La hora es la del contenedor = **UTC** (≈22:00 del día anterior en Colombia).
- **Advisory lock** (`pg_try_advisory_lock`, clave `8152026`) en `run_dw.py`: si la corrida anterior
  sigue viva, el tick se **omite** y sale con código 0. Es lo que hace seguro el `*/15`.
- El sync antiguo a `raw.odoo_apuntes` (`etl_odoo_incremental.py`) quedó **archivado**
  (`archivado/`, ya no corre); el DW lee de Odoo directo, no de `raw`. `raw.odoo_apuntes` sigue
  existiendo para el BI legacy pero ya no se actualiza por cron.

## Archivos clave
- `run_dw.py` — **entrypoint del cron** (dispatcher DW: ligera cada 15 min, completa en :00, rebuild 3/24).
- `etl_dw_marts.py` — ETL del DW (ver sección Data Warehouse).
- `cargar_mapeos.py` — carga los mapeos NO-Odoo de ventas (zona/cliente_padre/categoría) de Drive a
  `marts.map_*`. A demanda (ver sección Data Warehouse).
- `cargar_bi_datasets.py` — sube a `marts.bi_*` los datasets que el BI de Power BI leía de archivos
  LOCALES (Drive → PG). A demanda (ver sección "BI Power BI").
- `cargar_cclave_intranet.py` — **CUENTAS CLAVE desde la intranet (2026-11-23)**. El sell-out y el
  inventario de los retailers ya no se dejan en Drive: se suben en la intranet (Tableros -> Cargas de
  cuentas clave) y este módulo copia lo VIGENTE a `marts.bi_cuentas_clave_ventas/bi_inventario_cclave/
  bi_tiendas_cclave` (y hace upsert de `bi_cclave_cliente`). Lo llama `run_dw.py` en el tick `:00`,
  antes del refresco de las MV; a mano: `comparar` (solo mira) y `cargar`. Lee **por HTTPS** el
  endpoint `…/api/v1/dashboards-cclave/export/` de la intranet con un token (`INTRANET_CCLAVE_API` +
  `INTRANET_CCLAVE_TOKEN`); sin las dos no hace nada. ⚠ No es una conexión a la base: la de la intranet
  no tiene puerto público y vive en otro proyecto de Railway. ⚠ Cuatro guardas: lectura incoherente
  (token rechazado, respuesta que no es JSON o una carga aplicada a mitad de lectura), cero filas, un
  retailer que pierde más de la mitad de sus unidades (se salta con `--forzar`) y «sin cambios» (no
  recarga, para no mover `_loaded_at`). Tests: `python -m unittest tests.test_cclave_intranet`.
  Ver `docs/cuentas_clave_migracion.md`.
- `cargar_ecommerce.py` — **CONCILIACIÓN E-COMMERCE (2026-12-22)**: pedidos y transacciones de la
  tienda Shopify de Colombia y pedidos y facturas de cliente de Odoo a `marts.bi_shopify_pedido`,
  `bi_shopify_transaccion`, `bi_ecommerce_pedido_odoo` y `bi_ecommerce_factura_odoo`, que lee el
  cruce de la intranet (`apps/conciliacion`). DDL `41_ecommerce_conciliacion.sql`. Lo llama
  `run_dw.py` en el tick `:00`; incremental por `write_date` / `updatedAt` menos 2 h, con las claves
  `ecommerce_*` de `etl_control`. A mano: `estado`, `cargar [--seco|--completo]` y `comparar --dia`,
  que relee un día de las fuentes y lo compara columna a columna con `marts`.
  ⚠⚠ Las tablas se cargaron a mano el 2026-12-17 desde el equipo de Sebastián y su cargador
  **nunca llegó a GitHub**: este se reconstruyó leyendo producción, y `comparar` del 16-dic y del
  28-feb dio **todas las columnas iguales** (solo difiere lo que Odoo o Shopify cambiaron después).
  ⚠ Las facturas van **sin borradores**: si una vuelve a borrador se BORRA, porque el cruce la
  listaría como anulada. ⚠ Un pedido con 50 transacciones o más se pide entero aparte: guardarlo a
  medias haría que el cruce no encontrara el pago bueno. Tests: `python -m unittest tests.test_ecommerce`.
- `cargar_cuentas_clave.py` — el cargador ANTERIOR, desde Drive. ⚠⚠ **BLOQUEADO desde el 2026-11-23**:
  reemplaza la tabla entera con lo que haya en Drive, y para LASKIN, Locatel, Novaventa y Pasteur los
  Excel del histórico ya no están allí. Sus comandos de solo lectura siguen funcionando.
- `cargar_marketing.py` — carga la hoja de MARKETING de la intranet (TRM de datos.gov.co +
  Supermetrics/GA4/Search Console/Shopify). ✅ Desde el 2026-08-05 funcionan **la TRM y el
  GASTO PUBLICITARIO** (Meta/Google/TikTok por la Query API de Supermetrics, probado contra
  la API real: 1.296 filas desde 2026-01-01). ⚠ **Shopify, GA4 y Search Console siguen
  siendo esqueletos SIN IMPLEMENTAR** — tienen firma y comprueban su credencial, pero no hay
  codigo que llame a esas APIs: no confundir «escrito» con «implementado», que es justo lo
  que hizo perder una sesion. ⚠⚠ El mapeo de la respuesta de Supermetrics es **posicional**:
  la API devuelve etiquetas humanas (`Cost`, `Total conversion value`), no los codigos que se
  le piden. Enganchado a `run_dw.py` (paso 2b, tick :00).
- ⚠⚠ `cargar_cartera_responsables.py` **SE ELIMINO el 2026-08-04 (f)**, con la tabla
  `marts.bi_cartera_responsable` y la hoja `Responsables` de `base_cartera.xlsx`. El
  responsable de cobro **lo calcula la intranet** desde sus grupos de ventas: quien vende a un
  cliente responde de su deuda, asi que esto era una segunda fuente de verdad para las mismas
  personas — y se desincronizo dos veces en dos dias. Lo unico que queda aqui es el puente de
  vocabulario: la columna `categoria` de `bi_cartera_tipo_credito`.
- `refrescar_mv_dashboards.py` — refresca las MV que consumen los **dashboards de la intranet**
  (lo llama `run_dw.py` al final de cada corrida). Ver sección "Dashboards de la INTRANET".
- `classes/db_loader.py` — `DBLoader`: conexión PG, auto-DDL, UPSERT, carga incremental.
- `classes/drive_loader.py` — `DriveLoader`: lee Excel/CSV de Google Drive.
- `classes/send_mail.py` — `MailSender`: correos SMTP con adjuntos.
- `classes/clase_reportes_new.py` — `ReportClassNew` (~2500 líneas): motor BI manual.
- `archivado/` — código legacy (incl. `etl_odoo_incremental.py`, el antiguo sync raw ya retirado
  del cron, y `etl_odoo_historico.py`, que solo dropea tablas).

## BI Power BI — modelo `DASHBOARD POCION` (desconexión de archivos locales)
⚠ **TRANSITORIO**: se está reemplazando por los dashboards de la **intranet** (HTML dinámico, ver la
sección "Dashboards de la INTRANET" y `docs/dashboards_intranet.md`). Se mantiene mientras dure la
migración; **no se amplía**. Lo que aquí sea DAX/Power Query debe **portarse a SQL** en el DW.
Se trabaja **en vivo** contra el modelo abierto en Power BI Desktop vía **MCP `powerbi-modeling-mcp`**
(ListLocalInstances → Connect → `partition_operations`/`measure_operations`/`dax_query_operations`…).
Conexión PG del modelo: **DSN ODBC `pocion_marts`** (driver *PostgreSQL Unicode(x64)*, `SSLmode=require`),
base `railway`, esquema `marts`. ⚠ Se migró del conector nativo
`PostgreSQL.Database("switchback.proxy.rlwy.net:37790","railway")` a **ODBC** para que el refresco en el
Service no falle: el Postgres de Railway presenta un cert `CN=localhost` que rompe *verify-full*;
`SSLmode=require` cifra sin verificar hostname. Tablas → `Odbc.DataSource` (navegación `railway→marts→tabla`);
vistas `v_*` → `Odbc.Query` (el driver no las lista en la navegación). Ver `docs/bi_conexiones_marts.md`
(código M de cada consulta) y `docs/bi_refresco_gateway.md` (crear el DSN local/VPS + gateway).
- **Objetivo cumplido (2026-07-23):** el modelo ya **no lee archivos locales `G:\`**. 11 tablas repuntadas:
  - 9 a `marts.bi_*` (por `cargar_bi_datasets.py` + `cargar_cuentas_clave.py`): LINEAS, OFERTAS,
    BASE_CUENTAS_CLAVE, Clientes Impulso, PRESUPUESTO GENERAL, cliente_credito, CUENTAS_CLAVE ANEXO,
    INV CCLAVE ANEXO, TIENDAS_CCLAVE.
  - **NIELSEIQ** → `marts.bi_nielsen` (FECHA sale de `periods` "…fin dd/mm/yy"; MARCAS reclasificado en el loader).
  - **Cartera** → vista **`marts.v_cartera`** (agrupada por `numero`; RANGO MORA/ORDEN calculados en M).
  - Único que sigue no-local: `respuestas_cartera` (Google Sheets, web) — fuera de alcance.
- **⚠ Los cambios por MCP NO persisten:** hay que **Guardar el .pbix** (Ctrl+S). Reabrir sin guardar
  **borra todos los repuntes**.
- **Gotchas al repuntar** (ver memoria `pbi_desconexion_local`): nombres de columna en `bi_*` =
  `DBLoader._limpiar_columnas` (minúsculas, sin tildes/ñ, espacios→`_`) + `_loaded_at`/`_source_file` +
  `id SERIAL`; **NO quitar `id` en el M**; forzar cultura **`"en-US"`** en conversiones numéricas/fecha
  (el locale es-CO lee el punto decimal como miles e infla ×10/×1000); `partition Update` en batch a
  veces da "base version negative" (transitorio → reintentar); descubrir columnas reales con una
  tabla-sonda `Table.FromList(Table.ColumnNames(x),…)` + refresh + EVALUATE.
- **Deck financiero** (PyG/Balance): medidas `marts …` en `_medidas_odoo` sobre `fact_movimiento_contable`;
  clasificación por **código PUC** (no `nivel_movimiento`); la tabla legacy `Medidas PYG`/`base pyg`
  (CSV `base_consolidada`) fue **eliminada** (0 refs). Ver `docs/guia_bi_reporting.md` y memoria `pbi_pyg_clasificacion`.

## Data Warehouse — modelo estrella (esquema `marts`)  ⭐ trabajo activo
Nuevo pipeline separado del cron `raw`. **Un solo hecho** a grano de línea contable que sirve
ventas, cartera y estados financieros; en Power BI se importa ese hecho + dimensiones y se filtra
con **DAX** (no se duplican tablas). Docs: `docs/MODELO_ESTRELLA.md` y `docs/GUIA_OPERACION.md`.
**Referencia de comandos que se pueden correr y en qué casos: `docs/GUIA_OPERACION.md` §2.**
- `etl_dw_marts.py` — ETL del DW. Modos: `--full` (histórico), `--incremental` (write_date),
  `--rebuild [--desde --hasta]` (recrea por rango), `--dims` (solo dimensiones). Carga **por año,
  más reciente primero**; reintentos ante 502 de Odoo + reconexión de BD; refresco de dimensiones
  por su `write_date`; `marcar_reversos` y `aplicar_correcciones` al cierre.
- `run_dw.py` — **entrypoint del cron de Railway** (`railway.toml` → `*/15 * * * *`): ligera cada
  15 min, completa en el tick :00, rebuild del año actual días 3 y 24 a las 03h (solo :00), con
  advisory lock anti-solapamiento. Reemplazó al antiguo sync raw (archivado).
- `sql/marts/01..12_*.sql` — DDL: dims (`dim_fecha/cuenta/tercero/producto/diario/vendedor/
  empresa/centro_costo`), hecho `fact_movimiento_contable`, vistas (`v_ventas`, `v_cartera`,
  `v_balance_comprobacion`, `v_dq_analitica`), control (`etl_control`), calidad, `correcciones`,
  `10_centro_costo_odoo.sql` (dim CC 100% Odoo), `11_puc_canonico.sql` (canonicalización PUC, no
  destructivo), `12_estados_financieros.sql` (`seccion/concepto/nivel_movimiento` para estados
  financieros, desde `account.report`) y `13_puc_nombres.sql` (`clase/grupo/cuenta/subcuenta_nombre`
  desde `account.group`). `09_nivel_movimiento.sql` quedó **superseded** por 12. Todos idempotentes.
  **Ventas (14–16):** `14_ventas.sql` (`v_ventas_producto`, ventas netas a grano de producto, +
  `v_nc_sin_asignar` = NC sin factura enlazada, excluidas de ventas),
  `15_dims_ventas.sql` (enriquece `dim_tercero`: telefono/email/etiqueta/cliente_padre;
  `dim_producto.es_kit`; y `fact.equipo`), `15b_kits.sql` (`dim_kit_componente` + `v_ventas_explotada`) y
  `16_mapeos_ventas.sql` (mapeos NO-Odoo `map_zona/map_zona_cundinamarca/map_zona_bogota/
  map_cliente_padre/map_categoria`, poblados por `cargar_mapeos.py`).
- **Ventas desde el DW (reemplaza el pipeline de Excel `ReportClassNew.pipeline_bi`):**
  `v_ventas_producto` = líneas clase 4 con `es_venta` y `es_reverso IS NOT TRUE`, producto comercial
  (`codigo` LIKE `PCN%/KD%/TNG%/B8%`); netas por `venta_neta`/`cantidad_neta` (NC restan, la contabilidad
  ya enlaza la NC → no se casa por `ref`). Enriquecimiento antes local, ahora desde Odoo: `dim_tercero`
  += `telefono/email/etiqueta` (`res.partner.category`) `/cliente_padre` (`commercial_partner_id`);
  `dim_producto.es_kit`. **`equipo` (Equipo de ventas) va en el HECHO**, no en el
  tercero: `res.partner.team_id` está VACÍO en este Odoo (0 de ~206k) y el equipo vive en el asiento
  (`account.move.team_id`, 99,97% de las líneas de venta) — igual que el Excel, que lo mapea por
  factura. Se guarda como columna degenerada del hecho (patrón de `vendedor_id`). Kits: `dim_kit_componente` desde
  `mrp.bom` phantom (`cargar_kits`) + `v_ventas_explotada`. Poblado: `python etl_dw_marts.py --dims`.
  **Ventas en BI: ver `docs/guia_bi_ventas.md`** (las 2 formas de ver los kits + medidas DAX).
- **La NOTA CRÉDITO resta en el mes de SU FACTURA (`fecha_venta`)** — `19_nc_factura.sql` +
  `enlazar_notas_credito`. ⭐ **Auditar con `python diagnosticar_fecha_venta.py`** (solo lectura).
  El enlace NC→factura se arma con una **CASCADA DE EVIDENCIA** y el método queda en
  `map_nc_factura.metodo_enlace`: 1) `reversed_entry` (`reversed_entry_id`, el más fuerte), 2) `ref`
  (número de factura en la referencia, mismo cliente y candidato único), 3) `conciliacion`
  (`account.partial.reconcile`, el más débil: "se aplicó contra" ≠ "corrige a"). Medido 2026:
  2.617 NC enlazadas — **2.053 por `reversed_entry`**, 513 por conciliación, 51 por `ref`. La cascada
  rescató ~394 NC que antes no tenían conciliación y quedaban FUERA de ventas (`v_nc_sin_asignar` bajó
  de 45 NC/−304M a 11 NC/−31,9M en 2026; abril bajó 202M al entrar `RFEX2` −200,8M).
  ⚠ **`es_reverso` no ve las anulaciones que Odoo deja sin `reversed_entry_id`** → 2ª pasada
  `marcar_reversos_puente` (tras `enlazar_notas_credito` en `main`; exige `proporcion`>0,999 +
  cobertura clase 4 ≥99% + **misma firma producto:cantidad**). Sin ella, factura y NC netean a 0 pero
  **inflan el bruto y las unidades**: `FE7301` (09-mar-2026, 662,2M) ↔ `RINV254` (28-abr, −662,2M)
  dejaba marzo con bruto 8.252,9M en vez de 7.307,8M (neto igual). Ese par era el causante del salto
  ±600M mar/abr que se veía al comparar `fecha_venta` vs `fecha_factura`.
- **NOTA DÉBITO: NO es venta, salvo si ANULA una nota crédito** (`25_nd_factura.sql` +
  `enlazar_notas_debito`, puente `marts.map_nd_factura`). Regla de negocio: ventas = facturas − devoluciones.
  Si una devolución se anuló, no hubo devolución → se repone el valor **en el mes de la factura**, no en
  el de la ND. Cadena **ND → NC → FACTURA** por el `ref` de la ND (formato fijo `"<documento>, <motivo>"`,
  41 de 44 ND): `FE7281` (09-mar-2026) ← la anula `RINV/2026/0062` ← la anula `NDY1` (24-abr, 612,9M) →
  **`NDY1` suma en MARZO**. Antes sumaba en abril e inflaba el mes (era la 2ª mitad del salto mar/abr).
  Diarios ND = `dim_diario.codigo IN ('NDY','NDEXP')` (⚠ por **código**, no por nombre; son `tipo='sale'`
  igual que una factura). Las ND que apuntan a una FACTURA (cargo extra: `NDY4` 49,2M "Ajuste por
  precio") o sin `ref` quedan **fuera** → `marts.v_notas_debito_excluidas`. `es_nota_debito` sigue en
  `v_ventas_producto`/`v_ventas_bi` pero ahora marca **solo las ND que sí son venta**.
  Simetría útil: si la NC no se pudo enlazar a una factura, tampoco entra su ND → ninguna de las dos
  cuenta (2026: 21 de 44 ND son venta; ~103M de ND que anulan NC sin factura quedan fuera con su NC).
  ⚠ La visión **CONTABLE** sí lleva las ND (son ingreso): `v_ventas`, `v_balance_comprobacion` y
  `v_exportaciones` **no** las excluyen a propósito.
  ⚠ Al comparar contra el Excel, agrupar por `fecha_factura` **reproduce el error del Excel** (descarta
  las NC que no casan por `ref`+producto): sirve para comparar, no para reportar. Antes una NC restaba en su propio mes: `NCR1858` (mar-2026) corrige
  `FEVY80693` (nov-2025) y deprimía marzo e inflaba noviembre. Medido 2025-2026: **777 NC** en un mes
  distinto al de su factura, ~**6.584M** mal atribuidos. El enlace **solo existe en la CONCILIACIÓN**
  (`account.partial.reconcile`): la mayoría de NC no traen `ref` ni `reversed_entry_id`. El puente
  `marts.map_nc_factura` guarda `proporcion` (una NC puede corregir varias facturas → se **prorratea**;
  por eso `linea_id` no es único en la vista, ~76 de ~2.200 NC) y `fecha_venta`.
  ⚠ Se **excluyen las notas débito**: también son `out_invoice` y solo se distinguen por el **diario**
  (`Nota Debito Nacional Yumbo`/`Exportacion`). **3 fechas en `v_ventas_producto`:** `fecha_venta`
  (⭐ para VENTAS) · `fecha_factura` (propia del doc, para informe de NC por mes) · `fecha` (contable).
  ⚠ **NC SIN factura asignada NO cuentan en ventas:** una NC que no se pudo enlazar (no está en
  `map_nc_factura`) queda **fuera** de `v_ventas_producto`/`v_ventas_bi` (`AND NOT (out_refund AND
  m.nc_factura_id IS NULL)` en `14_ventas.sql`); se aíslan en **`v_nc_sin_asignar`** para conciliar a
  mano. Medido 2026: 45 NC / ~−304M (~−233M con factura de 2026, el resto emitidas contra facturas de
  años previos).
- **KITS — dos presentaciones y reparto de valor:** `v_ventas_producto` = **kits vendidos** (el kit es
  la unidad, tal como se factura); `v_ventas_explotada` = **unidades de producto** (kit repartido en
  componentes). ⚠ **No sumar ambas**: es el mismo dinero (los totales coinciden exacto).
  El valor del kit se prorratea por el **precio individual de cada componente**, con el promedio
  **dentro de su categoría de cliente** (`marts.v_precio_componente`; cascada: precio en su categoría →
  promedio global → partes iguales). A partes iguales desviaba 20-25% por producto.
  ⚠ **`es_kit` = kit REAL** (BOM phantom con componentes, 39 productos), **NO** `bom_count>0` — eso
  marcaba también los **fabricados** (139). Lo fija `cargar_kits`, no `refrescar_dimensiones`.
  ⚠ Odoo tiene **2 BOM phantom por kit** (77 para 39): `cargar_kits` toma **una sola** (la más reciente)
  y normaliza por el lote (`bom.product_qty`); sumarlas duplicaba las unidades de la explosión.
- **TRES LECTURAS DEL MISMO DINERO (2026-08-05)** en `v_ventas_producto` (y prorrateadas por
  componente en `v_ventas_explotada`/`v_ventas_bi`), **todas en COP**. ⚠⚠ **NO se suman entre sí:**
  | columna (`v_ventas_producto` / explotada) | qué es | 2025 |
  |---|---|---|
  | `venta_subtotal` / `venta_componente` | base, **sin** impuestos ← la medida de VENTAS | 82.418.538.975 |
  | `venta_subtotal_con_iva` / `venta_componente_con_iva` | base **+ IVA** (lo que dice la factura) | 97.611.567.272 |
  | `venta_total_factura` / `venta_componente_total_factura` | base + IVA **− retenciones** = lo que **paga** el cliente (la CxC) | 95.820.878.823 |
  El IVA **no está en la línea de venta**: vive en otra línea del mismo asiento. Los factores salen de
  **`marts.v_impuestos_asiento`** (`14_ventas.sql`), que agrega por documento la base (clase 4), el
  IVA (**2408**), la retención (**1355**) y el total a cobrar (líneas `es_cxc`) — **todo en COP**, así
  que el cálculo nunca toca los campos en moneda de la factura. Medido: factor **1,19** en gravado y
  **1,00** en exportación/excluido/exento; cero NULLs en 2024-2026; las tres vías (producto /
  explotada / bi) dan cifras idénticas.
  ⚠⚠ **`price_total` de Odoo NO es la venta con IVA** — es base + IVA − **retenciones**, o sea el
  valor **a cobrar**. Medido en el asiento 82410 (NCR69): 466.891 + 88.709 (19%) − 11.672 (2,5%) =
  543.928 = su `price_total` **y** su línea de Clientes. Usarlo como "con IVA" daba factor **1,1650**
  en 5.555 líneas por **6.024 M** (1,1550 con retención del 3,5%) y **subestimaba la venta**: la
  retención es un anticipo de NUESTRA renta que el cliente consigna por nosotros, no un menor ingreso.
  Se conserva en `fact.total_con_impuesto` porque responde bien a *otra* pregunta.
  ⚠⚠ **LA MONEDA — nunca sumar `subtotal`, `total_con_impuesto` ni `precio_unitario`.** Vienen **en la
  moneda de la FACTURA**, no en COP, y las exportaciones son **100% USD** (`price_subtotal` 500,00 USD
  contra un `balance` de −1.851.640 COP en la misma línea; razón `subtotal/venta_neta` = 1,0000
  nacional y **0,0003** en exportación). Sumarlos subestimaría la exportación **~3.900×**
  (1.708.605.877 COP en 2026). Los importes en COP son `debito/credito/saldo/venta_neta`.
  Verificación permanente: `fact.moneda` (COP/USD) y `sql/marts/32_iva_ventas.sql`.
  ⚠ **`precio_unitario` INCLUYE IVA** (58.900 con un `subtotal` de 49.496, `discount=0`): por eso
  `precio_unitario × cantidad` NO da `venta_neta`. No es un descuento.
  ⚠ El reparto del IVA es por asiento sobre TODA su base clase 4. Medido 2026: afecta a **4 líneas**
  excluidas de asientos con tarifa mixta (293.378 de IVA sobre 55.845 M = **0,0005%**). Separar por
  tarifa exigiría deducirla del NOMBRE de la cuenta, el antipatrón que el repo ya evitó.
  ⚠ `fact.total_con_impuesto`/`moneda` (de `price_total`/`currency_id`) se llenan **solo en las líneas
  cargadas desde 2026-08-05**; el histórico queda NULL salvo que se corra
  `python etl_dw_marts.py --backfill-iva` (~585 k líneas, **~100 min** de Odoo, de una sola vez, **no
  lo corre el cron**). Las tres medidas de arriba **no dependen de eso**: salen del asiento.
  ⚠ Recrear `v_ventas_producto` obliga a soltar **6 MV y 3 vistas** (`mv_ventas_presupuesto_mes` →
  `mv_ventas_mes`/`dia`/`kpi_mes`/`cliente_primera`/`recompra`/`kit_mes` → `v_ventas_bi` →
  `v_ventas_explotada` → `v_precio_componente`) y volver a aplicar 14 → 15b → 21 → 23 → 27 → **24**
  (los `GRANT` a `intranet_ro` se pierden al recrear las MV) y refrescar. Medido: 85 s en total.
- ⚠⚠ **EL FLETE QUE PAGA EL CLIENTE EN SHOPIFY NO SE FACTURA** (medido 2026-09-07 sobre agosto;
  auditor `python conciliar_shopify.py --csv <orders_export.csv> --salida <detalle.csv>`, solo
  lectura). **La prueba es la CxC**: la cuenta por cobrar del mes suma **972.082.539 = exactamente
  `base + IVA`**, mientras el cliente pagó **1.017.897.929** ⇒ los **34,2 M de flete no están en
  ninguna factura**, ni como venta ni en otra cuenta (`cxc_odoo = con_iva_odoo` en **todas** las
  filas del CSV). En Odoo todo Shopify cae en **una sola cuenta clase 4** (`41353801 VENTA DE
  COSMETICOS GRAVADO 19%`) y **no hay cuenta ni producto de transporte**.
  ⚠ **No es un fallo del DW —refleja Odoo con exactitud— sino una PREGUNTA CONTABLE ABIERTA**: si el
  cliente paga el flete, ¿debe ir en la factura? El repo la plantea con números y **no la responde**.
  ⚠⚠ **TRES cifras se llaman «la venta de Shopify» y las tres son correctas** (agosto): **1.017.897.929**
  lo que el cliente PAGÓ (con flete) · **972.082.539** lo que se le FACTURÓ (CxC con IVA) ·
  **953.387.670** venta de PRODUCTO COMERCIAL (`mv_ventas_mes`, lo que ve la intranet). Comparar dos
  cualesquiera de frente inventa un hueco — es lo que pasa cuando administración dice «975» y el
  tablero «953». El puente entre las dos últimas son los **kits sin código** (ver más abajo).
  Llave del cruce: `Name` de Shopify (`#157126`) ↔ **`account.move.ref`** =
  `fact.referencia` (casan 5.385 de 5.424 pedidos). Puente de agosto: Shopify 1.017.897.929 − 7,5M
  de pedidos `expired` (no pagados, Odoo no los factura) − 0,8M de 5 pedidos del 28-31 de ago que
  **se facturaron el 1-2 de sept** (`FE55848/55851/55852/55796/55502`, base × 1,19 = su `Total`
  exacto ⇒ borde de mes, **no un hueco**) − **34,2M de flete** = 975.421.259 = **el Odoo de esos
  pedidos AL PESO**; + 0,8M de 3 facturas de julio − 4,1M de 13 NC por retracto = 972.082.539 = el
  DW del mes. ⭐ **De los 5.385 pedidos comunes, cada uno cumple `dif = 0` o `dif = flete`: residuo
  0 ⇒ CERO huecos reales, todo agosto explicado.** ⚠ El auditor marca ese bloque «a revisar», no
  «hueco»: llamarlo hueco manda a contabilidad a buscar un dinero que sí está facturado. Shopify facturó 57,1M de flete y
  **regaló 22,9M** (envío gratis: `Shipping` 12.000 anulado por `Discount Amount` 12.000), de ahí
  que 2.539 cuadren exactos. ⚠ **`Taxes` del CSV NO es el IVA del 19 %** (7.168,91 en un pedido de
  214.500): el IVA se lee del **asiento** (clase 4 + cuenta 2408) y **el factor no se cablea** —
  sale 1,19000 exacto porque a consumidor final todo es gravado, pero se mide. ⚠ El borde de mes es
  **asimétrico**: el CSV filtra por `Created at` y el DW por `fecha_factura`. ⚠ Las NC **no traen
  `#`** (su `ref` es `'Reversión de: FE51933, motivo'`), así que salen como «solo en Odoo» sin ser
  un descuadre. Detalle en `docs/dashboards_intranet.md` §10.7.
- **QUÉ DEFINE UN «PRODUCTO COMERCIAL»: el PREFIJO del `default_code`**, una sola condición en
  `sql/marts/14_ventas.sql:213` (y `:259`): `codigo IS NOT NULL AND codigo LIKE 'PCN%|KD%|TNG%|B8%'`.
  Es una **convención de nombres**, no un campo del negocio. Auditor:
  **`python diagnosticar_producto_comercial.py`** (solo lectura; `--mes`, `--categoria`, `--salida`).
  ⭐ **UN PRODUCTO NUEVO ENTRA SOLO** — probado con **PCN34/PCN35** (primera venta 2026-06-03,
  presentes en `mv_ventas_mes` de agosto en **9 canales** cada uno, ≈472 M y ≈420 M). La duda «el
  tablero no cuenta los lanzamientos» es **infundada**: lo que se pierde es lo que no tiene código o
  lleva otro prefijo. (`PCN37 SERUM DE PUNTAS` existe pero aún no vende nada.)
- ⭐ **LA DEFINICIÓN NUEVA (decidida 2026-09-08, validada, AÚN NO APLICADA): producto terminado
  DENTRO DE UNA LÍNEA + `Disponible en PdV`.** ⭐ **Runbook y handoff completos:
  [`docs/ajuste_producto_comercial.md`](docs/ajuste_producto_comercial.md)** — la secuencia exacta,
  las tres cifras de agosto (801,0 hoy · 807,7 si se cambia el SQL **sin** arreglar Odoo ·
  **817,2 con las 3 fichas**) y lo que la intranet debe saber cuando las cifras suban. **Los 817 M
  NO salen solo de cambiar el SQL.** Los `Add On's` y los `Sachet` son producto terminado
  pero **no** son comerciales. El campo `available_in_pos` **ya está en el DW** como
  **`dim_producto.disponible_pos`** (`sql/marts/36_producto_comercial.sql`, aplicado y poblado).
  Efecto medido: **70 → 75 productos, +333.397.879 en 2026 (+0,51 %)**.
  ⚠⚠ **`available_in_pos` está STORED solo en `product.template`**; en `product.product` es un
  `related` con `store=False` (`fields_get`) ⇒ leerlo del producto repetiría el fallo de `valid_ean`.
  El ETL lo resuelve por `product_tmpl_id` con el caché **`plantillas_pos`** (patrón de
  `ciudades_odoo`). Repoblar: **`python etl_dw_marts.py --backfill-productos`** (⚠ `--dims` no
  sirve: va por `write_date`). Los 44 productos que quedan en NULL son borrados de Odoo y **no
  tienen ni una línea de venta** (verificado) ⇒ `IS TRUE` no pierde nada.
  ⛔⛔ **EL FLAG SOLO NO SIRVE: la condición lleva SIEMPRE la categoría además del flag.**
  `Descuento financiero en ventas` tiene `available_in_pos = true` y vale **−2.854.516.334** en 2026;
  definir «comercial» solo por el flag **hundiría las ventas**. Hay 5 productos así en el catálogo
  (`Discount`, `IMPUESTOS ASUMIDOS`, `(VTAS) IVA ASUMIDO`, un template sin nombre y ese).
  ⛔⛔ **PRIMERO 3 FICHAS EN ODOO, o el cambio saca del tablero 8,6 M que SÍ se venden** (regla de
  William: «si se está vendiendo, se debe mostrar»): (a) `KIT MASCARILL SOS + BOOSTER` (48.070.864)
  está en `.../Kits` **sin marcar en PdV**; (b) `PCNKIT16` (7.715.899) y (c) `PCNKIT39` (901.261)
  necesitan **categoría `PT/Kits` + PdV** (hoy están en `All`). ⚠ Los dos últimos **NO son
  «duplicados descartables»** —así se escribió el 2026-09-07 y era incorrecto—: venden en 2026, solo
  por Shopify, **en paralelo** a su gemelo archivado. Con las 3 arregladas el cambio suma **~390 M y
  no resta nada**; sin ellas suma 333 M y resta 8,6 M. Detalle en `docs/dashboards_intranet.md` §10.9.
  ⚠⚠ **NO dar por hecho que el SKU de Shopify existe en Odoo.** Búsqueda exhaustiva del 2026-09-08
  (`ilike` sobre `default_code` y `barcode`, en template **y** product, con archivados): de los 7 SKU
  que Shopify manda para estos kits **solo `PCNKIT16` y `PCNKIT39` existen** (y en categoría `All`,
  fuera de la lista de Kits); **`PCNKIT17`, `PCNKIT23`, `PCNKIT30`, `PCNKIT6` y `PCNKIT3` NO
  EXISTEN** — viven solo en Shopify. Odoo tiene 32 códigos `PCNKIT*` y la numeración **salta justo
  en los que Shopify usa**. ⭐ La lección: **el `default_code` no lo escribe la integración de
  Shopify**, así que el reporte no puede depender de él — y por eso la definición por categoría +
  PdV es la salida buena. Las fichas archivadas que reciben las facturas **no tienen ningún
  identificador**: `default_code` y `barcode` los dos en NULL.
- ⛔⛔⛔ **LA CAUSA RAÍZ DE LOS KITS: LE QUITARON EL `default_code` AL PRODUCTO EN ODOO Y EL PASADO SE
  REESCRIBIÓ** (medido 2026-09-08 — **no** es error de Shopify ni de despacho).
  Odoo escribe el concepto de la línea como `[default_code] nombre` **al crearla**, y ese texto es
  una foto que no se recalcula. En las **2.764 líneas de 2026** de los 9 kits el concepto trae el
  código en **todas**, y **coincide EXACTO con el SKU de Shopify (7 de 7 comprobables)**:
  `[PCNKIT16]` 1007 · `[PCNKIT17]` 576 · `[PCNKIT30]` 360 · `[PCNKIT39]` 333 · `[PCNKIT3]` 232 ·
  `[PCNKIT23]` 114 · `[PCNKIT22]` 92 · `[PCNKIT6]` 50.
  ⇒ **Sí tenían código el día de la venta.** Se lo quitaron el **18-19 de agosto**, y como
  `v_ventas_producto` identificaba el producto comercial por el **prefijo del código**, esas **2.752
  facturas de enero a agosto dejaron de contarse HACIA ATRÁS**: **390.085.901 sin IVA / 464.202.220
  con IVA**, 2.786 unidades. Los «huecos» de la numeración (3, 6, 7, 17, 22, 23, 30) **son esos
  códigos retirados**. Verlo: `conciliar_shopify.py --salida-kits-sku --odoo`.
  ⭐ **Nada se facturó ni se despachó mal.** Trazado `#157143`: `sale.order S179675`
  `delivery_status = full`, factura `FE49172` posted, albarán `MCALI/OUT/09457` en `done` el 1-ago
  12:05, y de bodega salieron los **4 componentes** del kit phantom (`PCN25`, `PCN01`, `PCN04`,
  `PCN19`). Lo que se rompió fue el **reporte**.
  ⛔⛔ **REGLA: no vaciar el `default_code` de un producto con histórico de ventas.** Cambia informes
  ya publicados. Si hay que reemplazar la ficha, la nueva nace **con categoría y PdV** y la vieja se
  archiva **conservando el código**. Y toda ficha nueva de kit nace en `PT/<Línea>` con PdV.
  ⭐ Lección para el DW: **una definición de venta no puede colgar de un campo mutable** — es el
  argumento de fondo para pasar a categoría + `disponible_pos`.
- ⭐⭐ **EL FLUJO YA ESTÁ BIEN: lo que queda es HISTÓRICO**
  (medido 2026-09-08). Venta de kits **sin código** por quincena: jul-1ª 152 facturas · jul-2ª 113 ·
  **ago-1ª 92 · ago-2ª 12 · septiembre NINGUNA**. Del **19 de agosto** en adelante los kits de
  Shopify caen en fichas **con código, en `PT/Kits` y con PdV** (`PCNKIT12`, `PCNKIT13`, `PCNKIT37`,
  `TNGKIT`, `B8KIT`…) que el tablero **sí** cuenta. Alguien limpió el catálogo de Odoo entre el 1 y
  el 18 de agosto: archivó las fichas viejas (`write_date = 2026-08-18`) y creó las nuevas
  (`PCNKIT16` el 19-ago, `PCNKIT39` el 21-ago).
  ⇒ **Lo que queda invisible es el histórico 1-ene → 18-ago: 390.085.901 sin IVA / 464.202.220 con
  IVA, 2.786 unidades, 2.752 facturas.** Listado kit ↔ SKU con `conciliar_shopify.py
  --salida-kits-sku`; detalle factura/cliente con `--salida-kits-detalle`.
  ⚠⚠ **NO es un error de la plataforma de Shopify ni un typo, y no hay nada que reclamarle.** Los 5
  SKU que Odoo no tiene (`PCNKIT17/23/30/6/3`) corresponden a **productos distintos** de los códigos
  vecinos de Odoo: `PCNKIT17 Kit Rizos largos y abundantes` contra `PCNKIT14 KIT RIZOS LARGOS E
  HIDRATADOS`, `PCNKIT30 Anti-Frizz Rizos` contra `PCNKIT29 Anti-Frizz LISOS Y ONDULADOS`… El nombre
  de Shopify coincide **exacto** con el de la factura de Odoo. Faltaba el **producto con código en
  nuestro catálogo**, no el SKU en Shopify.
  ⚠ **La única anomalía viva** es `PCNKIT16` (categoría `All`, sin PdV), que **seguía facturando el
  6-sep**: si se aplica la definición nueva sin completar su ficha, esa venta desaparece.
- ⚠⚠ **9 KITS *ARCHIVADOS* SIN `default_code` NO APARECEN EN NINGÚN TABLERO** (medido 2026-09-08).
  `v_ventas_producto` exige prefijo `PCN%/KD%/TNG%/B8%` y estos kits (`es_kit = true`) no tienen
  código, así que quedan fuera de `v_ventas_bi` y de **todas** las MV de ventas: **390.085.902 sin
  IVA en 2026** (16.201.235 solo en Shopify-agosto), de lo cual **99,7 % es SHOPIFY**.
  ⭐ **No son registros muertos: venden todos los meses de 2026** ⇒ **Shopify factura contra
  productos que Odoo tiene dados de baja**. Es un problema de datos en Odoo, no del DW.
  Listarlos: `conciliar_shopify.py --salida-kits`.
  ⚠⚠ **POR ESO CONTAR KITS EN LA UI DE ODOO DA 32 Y EN EL DW 41**: la categoría
  `Inventario/Producto Terminado/Kits` (id 205) tiene **32 activos con código + 9 archivados sin
  código**; la UI oculta los archivados y el ETL los trae a propósito (`CTX_ALL =
  {"active_test": False}`). **No es el Excel** (`es_kit` sale de `mrp.bom` phantom de Odoo, 70 BOMs /
  39 templates; el Excel carga `raw.dim_kits` desde una función **huérfana** de `drive_loader.py` que
  nada de `marts` lee) **ni es multiempresa** (los 41 tienen `company_id` vacío). Y **ninguno de los
  9 tiene un kit activo con el mismo nombre** ⇒ no son duplicados de los 32 (que venden 4.443 M).
  ⛔⛔ **NUNCA filtrar por `active`** (decisión de William): la venta histórica de un producto
  archivado tiene que seguir apareciendo, o **un informe de un mes cerrado cambiaría de cifra solo
  con el tiempo**.
  ⚠ Las cifras exigen **`clase_codigo = '4'` y `es_reverso IS NOT TRUE`**, igual que
  `v_ventas_producto`: sin ellos salían 389.845.461 / 16.020.142 (entraba una línea de kit anulada de
  −181.092) y dos informes del repo daban números distintos para lo mismo.
  ⚠ **La corrección NO es quitar el filtro**: en el mismo saco caen `Descuento financiero en ventas`
  (−2.854 M), ASESORÍA EN MERCADEO, COMISIONES, ARRENDAMIENTO, ALOJAMIENTO e INTERESES DE PRÉSTAMO,
  que **no son venta de producto** y están bien excluidos. La salida buena es la definición nueva.
- **Mapeos de negocio NO-Odoo (única excepción local, a demanda):** `cargar_mapeos.py` lee de Drive
  (`DriveLoader` + `DRIVE_IDS`) → `marts.map_*`: ZONA por depto+categoría (+ Cundinamarca por
  depto+ciudad), CLIENTE PADRE, y CATEGORÍA normalizada. Correr cuando cambie un Excel.
  `map_zona_bogota` quedó **DEPRECADA** (`Base_bogota.xlsx` ya no se usa; tabla creada pero vacía).
  ⚠⚠ **Y por eso `BOGOTÁ, D.C.` puesto en `Cundinamarca (CO)` NO se corrige** (medido el
  2026-09-24: **636 terceros con venta, 125,3 MM**). Parece un error de captura y contra el
  catálogo DANE lo es, pero **`map_zona` no tiene fila para Bogotá D.C.**: «corregirlo» los dejaría
  **sin zona**. El error les está dando la zona CENTRO **por accidente**, y es la buena. Si algún
  día se toca, primero la fila de Bogotá en el Excel de zonas de Drive. Los errores de departamento
  que **sí** hay que corregir son otros **253 terceros (47,1 MM**, de los que 138 cambian de zona);
  y hay **490 más (172,3 MM)** con ciudad **homónima** —Armenia, Barbosa, La Unión, San Martín
  existen en varios departamentos—, donde el catálogo **no puede decidir** y hace falta mirar a
  mano. ⚠ Ahí cayó **VIOLETA MAGICA S.A.S**: Armenia/Antioquia siendo sus hermanas Armenia/Quindío.
- **CATEGORÍA (tipo de cliente) consolidada — `fact.categoria`** (`17_categoria.sql` +
  `consolidar_categoria`, paso de cierre post-carga). Sirve igual a **ventas y contabilidad**. Se arma
  de **3 fuentes de Odoo, ninguna basta sola**:
  0. ⭐ **`category_id` del CONTACTO** (`res.partner`) → `dim_tercero.etiqueta`. **MANDA sobre las
     otras dos desde el 2026-09-24.** Es la única que describe al **CLIENTE**; las otras dos
     describen al **DOCUMENTO** y por eso se equivocan cuando se factura mal. Recupera la regla de
     `ReportClassNew.transformar_base()` que el DW no portó. ⚠⚠ `etiqueta` es un **cajón de sastre**
     (marketing de Shopify, proveedores, régimen fiscal), así que **solo vota lo que resuelve a una
     categoría COMERCIAL** de `map_categoria`; el resto se ignora solo, sin lista negra. `CALL
     CENTER` y `EXPORTACION` quedan fuera del vocabulario que vota (la primera es el `ELSE`, la
     segunda se decide antes). El m2m llega como `'A; B'`: si dos trozos resuelven a categorías
     distintas el voto **declina** y manda (1) — hoy pasa con **1 tercero** (`COOPIDROGAS; FARMACIA`).
     **Medido antes de aplicarlo**: mueve **201,4 MM de 172.410,8 (0,12 %)** en 4 pares de canal, y
     la venta total **no se mueve**. El caso que lo destapó: **VIOLETA MAGICA S.A.S** (tercero
     395933), etiquetado `DISTRIBUIDOR` como sus dos razones sociales hermanas, facturado con
     `partner_type_id = MAYORISTA NV` → salía en el canal equivocado en **todos** los tableros y
     **sin ningún error**.
  1. `partner_type_id` (cabecera del asiento) → `dim_tercero.tipo_cliente`. Sigue a (0).
     ⚠⚠ Se escribe con `COALESCE` y **nunca se borra**, así que corregir el contacto en Odoo **no
     propaga nada**: el valor malo se queda pegado hasta que se emita una factura nueva. La
     etiqueta sí se refresca — otro motivo para que mande ella.
  2. Analítico **plan 21 "Canal"** (`analytic_line_ids/x_plan21_id`) → **ya está como `fact.canal`**
     (el rol se deriva del nombre del plan). **Rellena** cuando falta (1). Existe porque la utilidad
     por cliente se mira por nombre del cliente pero **hay gastos de esos clientes cargados a
     TERCEROS** que desaparecerían del análisis; es lo que rescata las clases 5/6.
  Luego se replican las reglas de respaldo del Excel (`transformar_base`) **en su orden**:
  **EXPORTACION** (`es_venta` a cliente `EXTERIOR` **o** centro de costo `[EXPO]`; el `es_venta` evita
  meter gastos de proveedores extranjeros como AWS/Odoo Inc) → `equipo='Shopify'`→SHOPIFY →
  `equipo='Punto de venta'`→CALL CENTER → `CLIENTE`→CALL CENTER → base → default **CALL CENTER**.
  Cierra normalizando con `marts.map_categoria`. (La antigua regla "país extranjero→nombre del país"
  se **eliminó**: metía proveedores extranjeros como "United States".)
  ⚠ `fact.categoria` = categoría de **CLIENTE**; `dim_producto.categoria` es la de **PRODUCTO**
  (en `v_ventas_producto` se expone como `producto_categoria`). Son cosas distintas.
- **CIUDAD DEL TERCERO — `dim_tercero.ciudad`: EL CATÁLOGO MANDA, EL TEXTO LIBRE RELLENA**
  (`_ciudad_tercero` + `ciudades_odoo`, 2026-09-07). En Odoo la ciudad vive en **dos** campos:
  `city_id` (many2one al catálogo `res.city`, **1.172 municipios**) y `city` (char de **texto
  libre**). El DW leía **solo el texto libre** y ahora va en cascada: **`city_id` → `res.city.name`
  primero, `city` después**, `None` si Odoo no tiene ninguno.
  ⚠ **El motivo NO es la cobertura, es la NORMALIZACIÓN.** Medido sobre los 121.568 clientes con
  venta: el texto libre está poblado en el **99,82 %** y el catálogo en el **97,68 %** — o sea que
  el texto cubre *más*. El problema es que lo **digitan a mano** (quien vende por Shopify), así que
  el mismo municipio llegaba en muchas formas: **3.194 valores distintos para 1.172 municipios
  reales**. `'Bogotá'` (18.001), `'Bogota'` (2.458), `'BOGOTA'` (977), `'BogotÁ'` (584),
  `'Bogotá D.C.'`, `'Bogotá DC'`, `'bogota'`… todos son `'BOGOTÁ, D.C.'`. El catálogo además pone
  el nombre oficial donde el texto usa el corto (`'Cartagena'`→`'CARTAGENA DE INDIAS'`,
  `'TUMACO'`→`'SAN ANDRÉS DE TUMACO'`, `'Ubate'`→`'VILLA DE SAN DIEGO DE UBATÉ'`).
  **Impacto medido** (clientes / % de la venta 2025): **96,78 % de la venta NO cambia** (los dos
  campos ya coincidían exacto, 93.706 clientes) · **24.112 clientes / 2,80 %** son la misma ciudad
  con otra grafía ⇒ se consolidan (⭐ el objetivo) · **740 / 0,07 %** son **conflictos de dato en
  Odoo** (catálogo y texto apuntan a municipios distintos; gana el catálogo) · 194 / 0,01 % ganan
  ciudad donde no la tenían · 2.797 / 0,35 % solo tienen texto libre y **se conservan** · **19
  clientes / 1,2 M** siguen sin ciudad porque Odoo no la tiene.
  ⚠ Los 740 conflictos **no son todos errores del catálogo**: revisados los de más venta, casi
  siempre el catálogo es el que acierta (barrio→municipio: `'Bogotá bosa antonia santos'`,
  `'BAYUNCA'`→`'CARTAGENA DE INDIAS'`, `'LLORENTE'`→`'SAN ANDRÉS DE TUMACO'`; typo→oficial:
  `'LEGANIAS'`→`'LEJANÍAS'`). Los ambiguos son de **área metropolitana** (`'ENVIGADO'` vs
  `'ITAGÜÍ'`, `'CÚCUTA'` vs `'LOS PATIOS'`) y hay unos pocos que sí huelen a error del catálogo
  (`'BOGOTÁ, D.C.'`→`'SOGAMOSO'`). Se auditan con `python diagnosticar_ciudad_terceros.py`, que
  separa «misma ciudad, otra grafía» de «conflicto real» y los lista por venta.
  ⚠ **El id se resuelve contra el `name` del CATÁLOGO, no contra el display_name** del par
  `[id, nombre]`: `res.city.name` es `'MEDELLÍN'` y su display name `'MEDELLÍN (05001)'`. Parsear
  display names es atarse al `name_get` de Odoo. El catálogo se cachea una vez por proceso
  (`ciudades_odoo`, patrón de `cat_map_tercero`).
  ⚠ **`zip_id` NO entra en la cascada**: es el catálogo de códigos POSTALES (`res.city.zip`) y su
  nombre no es una ciudad sino `'130001-Urbano, CARTAGENA DE INDIAS, Bolívar'`. Y el char `zip`
  está poblado en **10 de 121.568** clientes (0,01 %).
  ⚠⚠ **NADA de esto se aplica a `departamento`**: sigue siendo `m2o_nombre(state_id)`, o sea
  `'Bolívar (CO)'` **con** el sufijo, porque de ese formato exacto depende el `LEFT JOIN` de
  `map_zona` en `24_rol_intranet.sql:62`. Validado: lo llevan **209.157** terceros, **0** se quedan
  sin él, y solo **7** clientes con venta (**0,00 %** de la venta) no tienen departamento.
  ⚠ Los campos y el row-builder viven en **`PARTNER_FIELDS` + `_fila_tercero`**, compartidos por
  las **dos** rutas que leen `res.partner` (`cargar_terceros` y `refrescar_dimensiones`) — antes
  estaban **duplicados literalmente**, que es cómo el DW se quedó leyendo un solo campo.
  **Repoblar: `python etl_dw_marts.py --backfill-terceros`** (⚠ `--dims` NO sirve: va por
  `write_date`). ⚠⚠ **Desplegar en Railway ANTES del backfill**: el `--rebuild` de los días 3 y 24
  corre `refrescar_dimensiones(full=True)` y con el código viejo borraría la repoblación entera.
- **IDENTIFICADOR EXTERNO DEL PRODUCTO — `dim_producto.codigo_barras` + `ean_valido`**
  (`33_producto_identificadores.sql`, 2026-08-06). `codigo` (`default_code`) es el código **interno**
  (`PCN01`) y no sirve para hablar con nadie de fuera; `codigo_barras` (= `barcode` de Odoo) es el
  que usan retailers y Nielsen. ⚠ **El código de barras y el EAN son el MISMO campo en Odoo**, no
  dos: verificado con `fields_get`, el único identificador *almacenado* es `barcode`. Medido en los
  85 comerciales: **36 con código** (36 de 46 productos **sueltos** = 78 %; **0 de 39 KITS**, que no
  llevan EAN registrado y **no** se les inventa desde sus componentes), todos con prefijo **770**
  (GS1 Colombia), 13 dígitos, `valid_ean` true y **únicos** (0 duplicados en los 330 del catálogo) ⇒
  sirve de llave de negocio. `ean_valido` separa los EAN reales de los placeholder `1000000...` del
  catálogo no comercial. ⚠ **`hs_code` (arancelario) y `unspsc_code_id` (categoría DIAN) NO se traen:
  están vacíos al 100 % en Odoo** — serían columnas todas NULL; si el negocio los llena, es una línea
  en el DDL y otra en `_fila_producto`. Los campos van en `PRODUCTO_FIELDS`/`_fila_producto`, que
  comparten las **dos** rutas que leen `product.product` (`cargar_productos` y `refrescar_dimensiones`)
  para que no se desincronicen. Se expone en `v_lk_producto`. Poblar: `python etl_dw_marts.py --dims`.
- **Exportaciones (PyG por país y cliente) — `18_exportaciones.sql` + `v_exportaciones`:** dos planes
  analíticos nuevos de Odoo. **Plan 20 "País"** (`[PAIS-*]`) ya está en `fact.pais_analitico`. **Plan 22
  "Cliente"** (`[CLI-ZAR-EC]`…) se captura ahora como **`fact.cliente_analitico`** (rol `cliente` en
  `derivar_plan_rol`/`construir_hecho`) — atribuye **ventas y gastos** al cliente correcto (los gastos
  de logística van a proveedores como TRANSTAINER, no al cliente; el analítico es lo que los enlaza).
  Backfill de lo ya cargado: `backfill_cliente_analitico` (vía `account.analytic.line.x_plan22_id`,
  ~4k líneas). **`fact.pais`** = `dim_tercero.pais` de la línea (país estricto; se puebla en
  `consolidar_categoria`). El código del cliente trae el país en el sufijo (`-EC/-PE/-US/-DO/-CO`);
  el "error de Colombia" venía de que `x_plan20` quedaba en `[PAIS-CO]` por defecto. `v_exportaciones`
  = todo lo `EXPORTACION` (o con `cliente_analitico`) para auditar y proyectar el PyG por país×cliente.
  **PyG por país: agrupar por `v_exportaciones.pais_destino`**, NO por `pais`: los gastos de
  exportación se cargan a proveedores logísticos colombianos, así que `pais` los deja en Colombia.
  El país sale del **plan 22 (cliente)**, no del tercero: `pais_destino` = **nombre del cliente**
  (`marts.map_cliente_pais`) → sufijo del cliente analítico (`[CLI-ZAR-EC]`→Ecuador) → país en el nombre
  del centro `[EXPO]` → `pais` si no es Colombia. El **nombre manda** porque al inicio el país se
  clasificaba mal y quedaba en Colombia: si un código quedara en `-CO` por error, el nombre lo corrige.
  `map_cliente_pais` es editable (patrón `ILIKE` → país; se siembra con `cargar_mapeos.py`); al sumar un
  cliente del exterior basta agregar la fila. ⚠ Se consulta con **subconsulta escalar `LIMIT 1`, no
  con JOIN**: un nombre puede matchear 2 patrones (el analítico de Leopharma contiene "Lepharma" y
  "LEOPHARMA") y un JOIN duplicaría la línea, doblando los importes.
  **Toda línea con plan 22 de un cliente NO-CO es `EXPORTACION`** (regla en `consolidar_categoria`):
  así entran los **costos** (clase 6) y los gastos de terceros que el analítico asocia a la exportación
  aunque el tercero sea colombiano — sin esa regla quedaban como `EXTERIOR` y el PyG perdía ~395M.
  Validado 2026 (ingresos/costo/gastos): Ecuador 947M/324M/26M · USA 273M/30M/8M · Dominicana
  261M/41M/18M · Perú 175M/**0**/9M. Pendientes de fuente: Perú sin costo tagueado y
  `[EXPO] EPO-08-2026 FEX 7` (14,4M) sin país en el nombre.
- ⚠ **`EXPORTACION` ≠ `EXTERIOR`** (Odoo usa la MISMA etiqueta `EXTERIOR` para clientes de exportación
  y para proveedores extranjeros): `EXPORTACION` = lo que **vendemos** afuera (+ logística `[EXPO]`);
  `EXTERIOR` = lo que **compramos** afuera (AWS, Odoo Inc, Apple…, clases 5/6 ≈ 3.465M). La regla manda
  a EXPORTACION solo las **ventas** (`es_venta`). Las categorías miden **ventas**; `EXTERIOR` queda
  como bucket de gastos de proveedores del exterior (hoy no se usa para reportar).
- **Fuente:** todo de Odoo (`account.move.line`+`account.move`, catálogos), salvo `dim_fecha`
  (calendario generado) y `correcciones` (overrides manuales).
- **Reglas del hecho:** `es_venta`/`es_reverso` (ventas = clase 4 sin **anulaciones reales**:
  factura + NC de reversión que la cubre ≥99%; **NO** por `payment_state='reversed'`, que en este Odoo
  lo pone también el **factoring** y las NC **parciales** — esas son ventas reales que sí cuentan),
  `es_cxc`+`saldo_pendiente` (cartera = residual por línea de CxC),
  `empresa_id` (multiempresa: 1=Aristizabal Hector Fabio, 8=PCN Poción), PUC por prefijo del código
  (`clase_codigo`/`grupo_codigo`). Fechas como DATE (`fecha`, `fecha_factura`,
  `fecha_vencimiento`) además de las `*_key`.
- **Clasificación para estados financieros (100% de los reportes de Odoo):** `dim_cuenta` trae 3
  niveles del árbol del reporte (`account.report`, es_CO): **`seccion`** (raíz:
  ACTIVOS/PASIVO/PATRIMONIO · Ingresos/Gastos/Costos…), **`concepto`** (intermedio, padre del leaf:
  Gastos, Activos corrientes, PATRIMONIO…) y **`nivel_movimiento`** (DETALLE/hoja, el nivel del PyG:
  Operacionales de administración, Costo de ventas, Deudores…), vía `cargar_clasificacion_reportes`
  (Balance id 24 + Estado de Resultados id 38). Cubre **todas las clases** (1–7). Match por
  **prefijo de código** de las líneas hoja (`engine='account_codes'`, prefijo más largo, con
  exclusiones `\(...)`): NO siempre a 2 díg (17/28 corriente/no corriente; 51 excluye 5160/5165). Sin
  dict manual `NIVEL_N2`. Flujo de efectivo (report 5) no tiene líneas por cuenta → follow-up. Ver
  `docs/MODELO_ESTRELLA.md` §11.
- **Jerarquía PUC por cuenta (nombres):** `dim_cuenta` también trae `clase_nombre/grupo_nombre/
  cuenta_nombre/subcuenta_nombre` desde `account.group` (es_CO, nombre más frecuente por prefijo;
  `cargar_puc_nombres`, `13_puc_nombres.sql`). Complementa (no reemplaza) los `*_codigo` y la
  clasificación de reportes. Ej.: 510506 → 5 GASTOS / 51 OPERACIONALES DE ADMINISTRACION / 5105
  GASTOS DE PERSONAL / 510506 GASTOS DE PERSONAL SALARIOS.
- **Roles de planes analíticos** (`canal`/`cliente_analitico`/`linea_producto`/`tipo_producto`/
  `pais_analitico`/`centro`) se **derivan del nombre** de `account.analytic.plan` en Odoo
  (`derivar_plan_rol`), no de IDs fijos; plan `La Poción` (id 3) = excepción legacy de centro de costo.
  Plan 22 "Cliente" → `cliente_analitico` (ver Exportaciones).
- **Canonicalización PUC (no destructivo):** en Odoo coexisten 2 códigos para la misma cuenta
  (8 vs 9 díg). `dim_cuenta` tiene `cuenta_canonica_id`/`codigo_canonico`/`nombre_canonico`
  (`11_puc_canonico.sql` + `canonicalizar_puc`): canónico = variante **más usada** de misma
  subcuenta (6 díg) + mismo nombre normalizado. El **hecho conserva el `cuenta_id` real de Odoo**;
  en Power BI se agrupa por `codigo_canonico`. Docs: `docs/MODELO_ESTRELLA.md` §10.

## Dashboards de la INTRANET — ⭐ EL DESTINO DE LOS TABLEROS (reemplazan a Power BI)
**Decisión del proyecto:** los tableros dejan Power BI y pasan a la **intranet**, una **app interna de
la compañía** (**otro repo**: `proyecto pocion/intranet`, app `apps/dashboards`), presentados como
**HTML dinámico** (gráficos web con ECharts que consultan la BD en vivo, con permisos por tablero
definidos por el admin). **Contrato de datos completo:
[`docs/dashboards_intranet.md`](docs/dashboards_intranet.md).**

- **Consecuencia de diseño: la lógica de negocio BAJA AL SQL.** La intranet solo hace `SELECT`, así que
  todo lo que en Power BI era una medida DAX o un paso de Power Query tiene que quedar resuelto en el
  DW (vistas, MV, columnas del hecho). Ya portados: exclusión de notas débito (era filtro DAX), mes de
  la nota crédito (`fecha_venta`), cruce ventas vs presupuesto por categoría (era un join manual).
  **Al añadir una regla nueva, va en SQL — no en DAX.**
- Se quitan de encima el techo de refrescos de **Power BI Pro** (8/día) y el **gateway**: el cron corre
  cada 15 min y la intranet lee directo.

- **⚠ REGLA: los dos repos NO se mezclan.** Todo lo de base de datos (DDL, MV, roles, refresco) vive
  **aquí** y se documenta **aquí**; la intranet solo hace `SELECT`. Cada repo cumple una función puntual.
- **Por qué hacen falta MV:** Power BI *importa* y agrega en memoria; un dashboard web consulta **en
  vivo** en cada carga. `v_ventas_bi` es vista sobre `v_ventas_explotada` (window functions) sobre
  `v_ventas_producto` (7 joins) → se reconstruye entera (910k filas) en CADA consulta. Medido
  2026-07-28: *ventas por mes* **6.892 ms** y *top 10 clientes* **8.277 ms** → con las MV, 318 ms y
  712 ms (**22× / 12×**). Con 5-6 paneles eran ~40 s de CPU de BD por usuario que abría el tablero.
- **`sql/marts/23_mv_dashboards.sql`** (fase 1 = hoja **Ventas**): `mv_ventas_dia` (176.979 filas,
  series temporales), `mv_ventas_mes` (851.515, desgloses y top-N — incluye producto y, desde el
  2026-08-21/24, **las tres lecturas del dinero: `venta`, `venta_con_iva` y
  `venta_total_factura`**, y desde el **2026-12-16 el DÍA en `fecha`**: se llama «mes» y su grano es
  el día, 1.052.987 filas. ⚠⚠ Para cambiar su DDL sin cortar los tableros,
  `migrar_ventas_mes_con_dia.py`, no el `23` a secas),
  `mv_ventas_kpi_mes` (296, conteos DISTINTOS: facturas/clientes/líneas), `mv_presupuesto_mes` (347,
  tipa `bi_presupuesto` que es todo `VARCHAR`) y **`mv_ventas_presupuesto_mes`** (360, ventas vs
  presupuesto por **mes × categoría**). Cada una con **índice ÚNICO** (lo exige
  `REFRESH … CONCURRENTLY`) + índices por fecha/periodo y por cada FK de filtro. Cuadre verificado:
  155.384.962.862 idéntico al origen, diferencia 0 mes a mes.
  ⚠️⚠️ **`venta_con_iva` (2026-08-21) existe porque la intranet NO puede leer `v_ventas_bi`.** El rol
  `intranet_ro` solo tiene permiso sobre las MV y los `v_lk_*` —whitelist de `24_rol_intranet.sql`, y
  así tiene que seguir—, así que la descarga por responsable de la intranet («ventas sin IVA / con
  IVA / IVA») no podía existir sin subir la medida a la MV. Es `SUM(v.venta_componente_con_iva)`, o
  sea la columna que `21_ventas_bi.sql` ya publicaba: **mismo grano, ningún consumidor cambia**. El
  IVA **no se guarda**: es `venta_con_iva - venta`. ⚠️ Y el factor **no es 1,19 en todo**: en
  EXPORTACION es 1,00000 porque no lleva IVA (ver `32_iva_ventas.sql`), así que un IVA de 0 en ese
  canal es el dato correcto y no un hueco.
  ⚠️⚠️ **`venta_total_factura` (2026-08-24) NO es «venta con IVA»**: es base + IVA − **retenciones**,
  o sea lo que el cliente PAGA. Medido en la MV para 202608: factor **1,15444** contra **1,18868** de
  `venta_con_iva`. Sumarla como venta se come la retención. Y en SHOPIFY las dos coinciden al peso
  (693.902.305), porque a consumidor final no hay retención — buena señal de que la columna sigue el
  comportamiento real y no un factor cableado. ⚠️ Puede venir **NULL** (el backfill solo puebla las
  líneas de venta), y un `SUM` de solo-NULL da NULL, no 0: el consumidor pinta un guion. Medido en
  202608: **0 filas en NULL**.
  Idempotente vía DROP+CREATE ⇒ re-ejecutarlo **reconstruye** (~43 s); el refresco rutinario NO usa
  este archivo.
- **PRESUPUESTO ↔ categorías de Odoo (filtro dinámico)** ⭐: la categoría del presupuesto es
  **`bi_presupuesto.canal`**, ⚠ **NO `categoria_cliente`** (esa es el NIVEL del cliente —
  DIAMOND/SILVER/GOLD — y viene vacía en 302 de 347 filas). `mv_presupuesto_mes` expone ahora
  **`categoria`** = `canal` normalizado con **`map_categoria`**, que es el vocabulario de
  `fact.categoria`. Los dos vocabularios ya coincidían casi 1:1; solo hubo que añadir a
  `cargar_mapeos.py`: **`INTERNACIONAL`→`EXPORTACION`** y los typos de Odoo
  **`CL,IENTE`/`CLENTE`/`CLIENTE`→`CALL CENTER`**. El cruce vive en
  **`mv_ventas_presupuesto_mes`** (`FULL OUTER JOIN`, para que una categoría con presupuesto y sin
  ventas —o al revés— siga apareciendo) con `venta/presupuesto/cumplimiento_pct/falta`.
  ⚠ Se refresca **AL FINAL** (lee de `mv_ventas_mes` y `mv_presupuesto_mes`). Asimetrías: presupuesto
  **solo 2026**, **sin empresa** (suma HFA+PCN) y `venta` por **`fecha_venta`** (no admite
  `date_basis=factura`). Cuadre verificado: `SUM(venta)` idéntico a `v_ventas_bi`.
- **`sql/marts/37_devoluciones_dashboards.sql`** (2026-09-08): **`mv_ventas_devoluciones_mes`**
  (246 filas), las **DEVOLUCIONES** (notas crédito de venta) por `empresa × mes × canal`, contadas
  por la **fecha de la NC**. ⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS.** Va en `MVS_VENTAS`
  (cada tick: sale del hecho). Existe porque **ningún** objeto concedido a `intranet_ro` tenía
  devoluciones —revisados los 44 `GRANT`, cero coincidencias de `devol|nota_credito|refund`— así que
  la intranet y el MCP no podían responder nada del tema: **faltaba la fuente, no el prompt.**
  ⛔⛔ **`venta` YA ES NETA DE DEVOLUCIONES: nunca restarle estas cifras.** La **anulación total**
  (`es_reverso`) hace que `v_ventas_producto` excluya la factura **y** su NC, y la **NC enlazada**
  (`map_nc_factura`) ya resta dentro de `venta` en el mes de su factura original. La MV es
  **informativa**, no un ajuste.
  ⛔ **La tasa NO es columna, a propósito**: se agrega y luego se divide
  (`SUM(con_iva)/SUM(facturado_con_iva)`). Guardarla invitaría a promediar filas, y en la empresa
  pequeña salen tasas del 20 % sobre 4 facturas. ⚠ `facturado_con_iva` **puede ser 0** ⇒ tasa no
  calculable, guion y no 0 %. ⚠ **El grano lleva empresa y hay que sumarla** para la vista del canal
  (Shopify factura por las dos: febrero 2026 = 4.468 + 491 facturas).
  ⚠ Importes **en positivo** con `abs()` (en el hecho `base`/`iva` son negativos y `cantidad`
  positiva) para que nadie los sume a `venta` «para restar»; el IVA sale del **asiento**, no de un
  factor fijo. Medido en Shopify 2026: tasa media **0,30 %** (banda 0,19-0,42 %), máximo **abril**
  9.486.570/56 NC, mínimo **junio** 1.700.430/9 NC; **abril es volumen, no calidad** (18.426
  facturas y tasa normal). ⚠ En Shopify **12 de 13 son anulación completa** del pedido, no parcial,
  y la NC **no trae el `#`** del pedido. Contrato en `docs/dashboards_intranet.md` §10.10.
  ⚠ La **tool del MCP** vive en el repo `intranet`: su descripción debe llevar los sinónimos
  (devolución/retracto/nota crédito/NC/reversión/anulación/refund) y la regla de que `venta` ya es
  neta.
- **`sql/marts/24_rol_intranet.sql`**: rol **`intranet_ro`** + vistas de lookup `v_lk_tercero`,
  `v_lk_producto`, `v_lk_vendedor`, `v_lk_empresa`. Espejo de `20_agente.sql`: **NO** se concede
  acceso al hecho, a `dim_*` crudas, a `v_ventas_bi` ni a las `bi_*`. `v_lk_tercero` **excluye
  a propósito** NIT/teléfono/email (208k terceros; un tablero de ventas no necesita datos personales).
  Verificado: lee los 9 objetos permitidos y recibe `permission denied` en los 6 prohibidos y en
  `CREATE`/`INSERT`/`REFRESH`. La contraseña **no va en el repo** (`ALTER ROLE … PASSWORD` aparte).
- **`refrescar_mv_dashboards.py`**: lo llama **`run_dw.py` al final** de cada corrida (después del
  incremental **y** del rebuild), en `try/except` — si un tablero no se refresca, el ETL igual
  termina bien. ~45 s las 4 MV. Registra cada refresco en **`marts.bi_mv_refresh`** (la intranet usa
  `MAX(refreshed_at)` como versión de caché y para mostrar "datos actualizados hace X").
  ⚠ `REFRESH … CONCURRENTLY` **no admite transacción** → la conexión va en `autocommit`; y exige la
  vista ya poblada + índice único (si falla por eso, reintenta sin `CONCURRENTLY`).
- **Reglas de uso** (detalle en el doc): el valor **siempre** con `venta`; ⚠ nunca `cantidad_neta`
  (nivel KIT, se repite → infla ~30%); **`facturas` NO es aditivo** (usar `mv_ventas_kpi_mes`); la
  fecha de negocio es `fecha_venta` (la NC resta en el mes de SU factura); ids nulos → `-1` y textos
  → `'(sin …)'` por el índice único.
- **Limitaciones del origen a tener en cuenta**: el presupuesto es **solo 2026** y **no tiene columna
  de empresa** (no se puede separar HFA / PCN); las ventas empiezan **2024-06-01** (YoY 2025 vs 2024
  parcial); todas las `bi_*` son `VARCHAR(512)` → si cambia el Excel origen, **revalidar los casts**.
- **`sql/marts/26_contabilidad_dashboards.sql`** (fase 2 = hoja **Contabilidad**, aplicada
  2026-07-29): sustituye las **seis** sub-páginas del informe (PYG · Situación Financiera · Flujo de
  Efectivo · Comportamientos · Detalle · KPIs). ⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS** de
  este (concede los `GRANT` y numéricamente va antes). El DDL entero se aplica en **12,7 s**.
  - **`v_dim_cuenta_bi`** — las **14 columnas que en Power BI son calculadas DAX**
    (`concepto_contable`, `orden_informe`, `categoria_gasto`, `concepto_balance`/`orden_balance`,
    `clasif_liquidez`/`orden_liquidez`, `bal_nivel1`/`bal_nivel2` + sus `orden_*`, `cuenta_etiqueta`,
    `flujo_renglon`/`flujo_actividad`/`orden_flujo_actividad`) más `es_dya`, `es_dya_linea`,
    `signo_pyg`, `signo_bal`.
    ⚠ **ES UNA VISTA, no columnas materializadas en `dim_cuenta`, y es deliberado**: el `upsert` del
    ETL solo escribe las columnas del DataFrame, así que un `ALTER`+`UPDATE` sobreviviría en las
    cuentas existentes pero **cada cuenta nueva entraría con las 14 en NULL** y caería a un bucket sin
    etiqueta hasta que alguien re-ejecutara el UPDATE a mano. Y entran de continuo: `dim_cuenta` pasó
    de **1.939 (1-jul) a 1.945 (29-jul)**. Son 1.945 filas: el `CASE` es gratis.
    ⚠ La clasificación va por **CÓDIGO PUC**, nunca por `nivel_movimiento`/`seccion`/`concepto`: esos
    solo están poblados para la **empresa 8**, así que basar las medidas en ellos deja a HFA en blanco.
  - **`mv_contab_cuenta_mes`** (9.366 filas) — la **única** MV que escanea el hecho; grano
    empresa × mes × cuenta, por **fecha CONTABLE**. Las tres siguientes **derivan de ella** (así se
    pasa de 4 escaneos de 4,37 M a 1).
  - **`mv_balance_mes`** (14.949) — clases 1/2/3, con `movimiento`, `saldo_acum` y
    `saldo_presentacion`. ⚠ **DENSA** (`generate_series` × pares empresa/cuenta con `LEFT JOIN`):
    una cuenta bancaria sin movimientos **sigue teniendo saldo**; sin la rejilla desaparecería en los
    meses tranquilos y el acumulado saltaría sin hueco.
  - **`mv_pyg_mes`** (972) — clases 4/5/6/7, grano empresa × mes × `concepto_contable` ×
    **`cuenta_codigo` (N4)**. ⚠ **El N4 en el grano no es opcional**: sin él 5160/5165 caen dentro del
    grupo 51 y EBITDA, resultado operativo y la línea de D&A **dejan de ser calculables**, y no se
    recupera después.
  - **`mv_flujo_mes`** (351) — solo los renglones **agregables**, con el signo ya resuelto (un aumento
    de activo consume caja). Los derivados y los de stock (caja inicial/final) los arma la intranet.
  - **`mv_contab_tercero_mes`** (250.526) — ⚠ **PIVOTADA a columnas** (`ingresos`, `costos`, `gastos`,
    `ingresos_no_op`, `gastos_no_op`, `utilidad`): hay **137.612** terceros con movimiento contable, y
    con el concepto en filas serían ~1,7 M. El top-N se resuelve con `LIMIT` **en SQL**.
  - **`mv_contab_centro_mes`** (564, expone `plan` porque los centros mezclan centros reales con
    proyectos `[EXPO]`) y **`mv_contab_canal_mes`** (611).
  - **Semillas `bi_pyg_renglon`** (catálogo y **orden decimal** de los renglones derivados: 5.1, 9.1,
    10.1, 12.5, 15.5) y **`bi_tasa_renta`** (`(1, 0.39)`, `(8, 0.35)`). Van en la base y no en el
    código de la intranet: las tasas cambian con cada reforma y el orden no puede vivir duplicado.
  - **`v_lk_cuenta`** para `intranet_ro`. El **hecho contable y `dim_cuenta` siguen NEGADOS**
    (verificado con `has_table_privilege`).
- **⚠ LAS DOS REGLAS DE GASTO NO SON SIMÉTRICAS** (lo más fácil de equivocar de la hoja):
  admin = grupo **51 EXCLUYENDO** `cuenta_codigo` 5160/5165 · ventas = grupo **52 COMPLETO** (sí
  incluye 5260/5265) · D&A del renglón = 5160/5165 · **addback del EBITDA** = 5160/5165/**5260/5265**.
  Signo de presentación: `clase_codigo IN ('4','2','3') → −1`.
  **Verificado al peso** contra el informe (PCN mayo-2026): ingresos 6.830.236.960, costo
  2.801.095.140, admin 404.721.946, ventas 2.651.211.097, D&A 3.132.892, D&A total 6.469.192,
  provisión al 35 % 340.956.034.
- **⚠ Lo que se midió antes de escribir el DDL** (y que lo hace defendible): 33 meses de datos
  contables (2023-12-31 → 2026-08-09), 4.375.278 líneas, y `SUM(debito)-SUM(credito) = **−0,01**` ⇒
  la partida doble cuadra y el asiento de apertura está dentro del rango, así que **el saldo
  acumulado se puede calcular**. Sin ese dato los saldos estarían desplazados por una constante y el
  balance **seguiría "cuadrando"**: el error sería simétrico e invisible. Además: **0** cuentas sin
  código en las clases 1-7 y las clases 8/9 **sin un solo movimiento**.
- **⚠ Los estados financieros NUNCA se consolidan** (la intranet exige UNA empresa y responde 400 sin
  ella). Cinco motivos: los dos PUC son casi disjuntos (**923 de 924** cuentas las usa una sola
  empresa), HFA no tiene grupo 51 (todo su opex va al 52), la clasificación de Odoo solo está poblada
  para la 8, las tasas de renta difieren, y hay **intercompañía** — el 4.º proveedor de PCN es la
  propia empresa 1 con 714 mill., que un consolidado duplicaría sin que nada lo detecte.
- **⚠ Tres cálculos del informe de Power BI están MAL y la intranet los CORRIGE** (decisión de
  William): la Situación Financiera mostraba el **movimiento del mes** y lo llamaba balance, con las
  cuentas de resultado dentro (de ahí que su `Total` diera 0,00 — era la partida doble completa);
  el Flujo daba a «financiación» el mismo valor que a «inversión» (85.188.799,95) teniendo
  obligaciones financieras de −1.702.189.935,80; y los KPIs salían en **días negativos**. Con
  `saldo_acum` el balance cuadra: `ACTIVO = PASIVO + PATRIMONIO + resultado`, diferencia **0,00** en
  la empresa 8. **No volver a "arreglarlo" para que cuadre con Power BI.**
- ⚠⚠ **CREAR UNA MV SOBRE UNA `bi_*` LE CAMBIA LA FORMA DE RECARGARSE** (medido 2026-08-03).
  `DBLoader.cargar(if_exists='replace')` recargaba con `DROP TABLE` + `CREATE`, y Postgres **rechaza
  el DROP** en cuanto una vista/MV cuelga de la tabla. Resultado entre el 28-jul y el 3-ago: la carga
  del presupuesto fallaba, **no se insertaba ni una fila**, `bi_presupuesto` se quedaba con el dato
  del 23-jul y el resumen solo decía `ERROR carga` con las 348 filas al lado — se lee como éxito. El
  ETL nunca se enteró porque estas cargas son a demanda, no del cron.
  **Ya está resuelto**: `cargar()` detecta dependientes (`_dependientes()`, vía `pg_depend`) y recarga
  con **`TRUNCATE` + `INSERT` en UNA transacción** (un commit por lote dejaría una ventana con la tabla
  vacía, y un fallo revierte también el TRUNCATE ⇒ se conserva el dato anterior completo).
  ⚠ **NO usar `DROP ... CASCADE`** aunque lo sugiera el `HINT` de Postgres: se lleva las MV **y sus
  `GRANT` a `intranet_ro`**, y la intranet responde *relation does not exist* hasta re-ejecutar el DDL
  de la hoja **y** `24_rol_intranet.sql`.
  Afecta a 5 tablas: `bi_presupuesto`, `bi_nielsen` y las tres de cuentas clave
  (`bi_cuentas_clave_ventas`, `bi_inventario_cclave`, `bi_tiendas_cclave`). `bi_cartera` **no**, aunque
  aparezca en `30_cartera_dashboards.sql`: ahí es un `INSERT … SELECT` de siembra, no una vista.
  ⚠ Si el Excel origen **pierde o renombra** una columna, la recarga **se aborta a propósito** con
  mensaje: truncar sin ella dejaría a la MV leyendo una columna que nadie alimenta —toda en NULL, sin
  un solo error— y el tablero mostraría huecos como si fuera un problema del negocio.
- **Recargar un dataset del BI**: `python cargar_bi_datasets.py --dataset presupuesto_general` carga
  **solo** ese archivo (~8 s contra ~4 min de la corrida completa, que se va casi entera en descargar
  los 9 Excel de Nielsen) y refresca **solo** las MV que dependen de él. El mapa tabla→MV es
  `refrescar_mv_dashboards.MVS_POR_TABLA` y vive ahí, no en los cargadores, para que no se
  desincronice; su orden respeta las derivadas (`mv_presupuesto_mes` antes de
  `mv_ventas_presupuesto_mes`). ⚠ Recargar la tabla **no** actualiza la MV: sin ese refresco el
  tablero sigue mostrando lo viejo hasta el siguiente tick, y las de Nielsen/cuentas clave hasta el
  próximo `:00`.
- **Refresco separado**: `refrescar_mv_dashboards.py` divide `MVS_VENTAS` (cada tick) de
  `MVS_CONTAB` (**solo el tick `:00`**, cuando `run_dw` corre completo). Las contables son de grano
  mensual y en los ticks ligeros las líneas nuevas llegan aún **sin `categoria`**.
  ⚠ **El orden de `MVS_CONTAB` no es negociable**: `mv_contab_cuenta_mes` va primera y tres derivan
  de ella; al revés se servirían datos del refresco anterior con un `refreshed_at` nuevo, y **nada lo
  delataría**.
- **`sql/marts/27_ventas_dashboards_fase2.sql`** (fase 3 = las **9 sub-páginas restantes de Ventas**
  + una nueva que no existe en Power BI, aplicada 2026-07-30, 20,6 s). ⚠ **Re-ejecutar
  `24_rol_intranet.sql` DESPUÉS.** Añade `mv_ventas_kit_mes` (800 filas), `mv_ventas_cliente_primera`
  (120.978) y `mv_ventas_recompra` (1.075), más dos semillas de negocio
  (`bi_producto_lanzamiento`, `bi_ciclo_vida`). Los dos lookups crecieron **en el 24**, que es su
  casa: `v_lk_producto` + `linea`/`linea_categoria`, `v_lk_tercero` + `zona`.
  Contrato completo y todas las mediciones en `docs/dashboards_intranet.md` §10.
  - ⚠ **`bi_lineas` se une por el CÓDIGO de los corchetes, no por el nombre**: por código casan
    35/35 filas y cubren el **94,43 %** del valor 2026; por nombre solo 16/35 y **39,90 %**. Con el
    join malo el negocio cae en «(sin línea)» y parece un hueco de datos que no existe. Los 5
    productos que sí faltan son reales (PCN32-36, CONTROL CASPA/ANTICAÍDA) y hay que **añadirlos al
    Excel `LINEAS Y CATEGORIAS.xlsx`**.
  - ⚠ **Las unidades de kit salen de `v_ventas_producto`, NO de la vista explotada**: allí un kit
    aparece una vez por componente con la *misma* `cantidad_neta` → 139.370 en 2026 contra las
    **32.851** reales (×4,2). El **valor** sí coincide por las dos vías (6.269.015.175 en 2025).
  - ⚠ **`mv_ventas_recompra` lleva columna `nivel` y sus niveles NO se suman**: un
    `COUNT(DISTINCT factura_id)` por cliente no se rueda hacia arriba (comprar A una vez y B una vez
    = «1 vez» por producto pero «2 veces» en total). Medido: `canal` suma 43.741 clientes y `total`
    da 43.557. Y **no lleva empresa a propósito**.
  - ⚠ **La fecha de lanzamiento NO es derivable** y no se debe sacar de `MIN(fecha_venta)`: la
    historia arranca en 2024-06 y el informe muestra lanzamientos de 2021. Sembradas 17 fechas
    legibles de la captura; el resto queda sin fila y la intranet dice «sin fecha de lanzamiento».
  - ⚠ **No fijar cifras de 2026 en un test**: el ETL corre cada 15 min. En el mismo día MAYORISTA NV
    pasó de 18.126.483.426 a 18.135.911.362. Usar **2025** (cerrado: venta 82.417.391.917) o
    invariantes («las 4 zonas suman el total del canal»).
- **`sql/marts/28_nielsen_dashboards.sql`** (fase 4 = hoja **Nielsen**, aplicada 2026-07-30, 12 s).
  ⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS.** `mv_nielsen_semana` (256.072 filas, agregada) +
  `mv_nielsen_item_semana` (636.106, con `dist_num`) + las semillas `bi_nielsen_market` y
  `bi_nielsen_marca_propia`. `MVS_NIELSEN` va **solo en el tick `:00`**: el dato es semanal.
  ⭐ **`bi_nielsen_market.tiene_detalle_item` (2026-09-07)** — `FALSE` en un solo market,
  `SUPERMERCADOS (derivado)`, porque **ese universo no existe en `mv_nielsen_item_semana`**: sale de
  una resta y un `COUNT(DISTINCT item)` no se resta. La intranet la consume **igual que
  `tiene_valor`**: si es `FALSE`, todo lo que baje al grano de producto (ranking por ítem, share por
  ítem, `dist_num`, el conteo de productos de los KPI y el de `comparar`) devuelve `no_calculable`
  con su razón — **nunca un `0` ni un «sin datos con estos filtros»**, que culpa al usuario de una
  limitación del dataset. Sin esta señal la intranet pedía igual y recibía 0 filas en silencio.
  ⚠ Va en la tabla y no derivada con un `EXISTS`: son metadatos del contrato y el `EXISTS` se pagaría
  sobre 636 k filas en cada petición. Se añade con `ALTER TABLE … ADD COLUMN IF NOT EXISTS` ⇒ la
  tabla **no se recrea**, el `GRANT` no se pierde y **no hay que re-ejecutar el 24 por esto**
  (verificado: `has_table_privilege` sigue en `true`).
  `bi_nielsen` crudo **sigue negado**. Contrato y todas las mediciones en
  `docs/dashboards_intranet.md` §11. Cuadra al segundo decimal con el informe (farmacias:
  474.124.569.959 · 18.586.406 und · 207 marcas · 2.589 productos · las 3 categorías exactas).
  - ⚠⚠ **LOS MARKETS NO SE SUMAN, Y SUS NOMBRES ENGAÑAN** (re-medido 2026-08-06, export nuevo con
    un market más). Jerarquía **medida, no deducida del nombre**: `NEW TOTAL SUPERMERCADOS +
    FARMACIAS` 2.501.713.761.171 ⊃ {`NEW TOTAL COLOMBIA` 2.017.542.626.003, `TOTAL COLOMBIA
    FARMACIAS` 484.179.801.326}; `TOTAL CO ECOMMERCE` 131.244.863.164 queda **fuera**.
    ⭐ **`NEW TOTAL COLOMBIA` NO es el total del país: es SUPERMERCADOS.** Pruebas: la suma
    supermercados+farmacias da el combinado con **0,00035 %** de diferencia (y el ecommerce no
    cabe), y celda a celda `(combinado − farmacias)` = `NEW TOTAL COLOMBIA` **al peso en 74.804
    de 75.381 celdas (99,23 %)**, con 0 negativos en las 56.815 celdas de farmacias.
    ⇒ **NO crear un market «supermercados derivado»**: ya existe con ese nombre engañoso;
    duplicarlo daría dos opciones del selector para el mismo universo. Se corrigió la **etiqueta**
    (`NEW TOTAL COLOMBIA` → «Supermercados») y `es_universo_total` pasó al **combinado**.
    ⚠ La semilla `bi_nielsen_market` usa **`ON CONFLICT DO UPDATE`** (no DO NOTHING): es jerarquía
    medida, no preferencia editable, y con DO NOTHING el archivo y la base se desincronizaban.
  - ⚠ **El viejo `Total Colombia Supermercados` no traía valor ni unidades** y **ya no viene** en
    el export; el combinado que lo reemplaza **sí** los trae (79.917 de 79.917 filas). ⚠ El export
    del 2026-08-06 además **re-midió el e-commerce** (20.355→48.733 filas, 77.582→131.245 M), así
    que su share no es comparable con antes de esa fecha; el de farmacias sí (valor idéntico).
  - ⚠ **La marca propia solo está medida en FARMACIAS (desde 2024-12-15) y ECOMMERCE (desde
    2024-12-22)**. En el total nacional no aparece. Un 0 % ahí es «no nos miden», no «no
    vendemos» — y los 4 universos se exponen igual porque la hoja también sirve para estudiar
    mercados antes de entrar.
  - ⚠ **`dist_num` es un porcentaje POR ÍTEM** (0,016 a 69,47), no un share: la suma por
    categoría/semana da 1.814 %. Solo vive en la MV de ítem.
  - ⚠⚠ **CORREGIDO 2026-08-06: el UPC de Nielsen SÍ es nuestro EAN (18 de 18).** Aquí decía «no
    casa con ningún código propio (0 de 18)»; **era falso y el error estaba en la prueba**, que
    comparó el UPC contra `dim_producto.codigo` (`PCN01`, el interno). Contra
    `dim_producto.codigo_barras` casan los 18 exactos. El cruce sell-out ↔ sell-in es posible por
    EAN, pero **aún no está construido**: `mv_nielsen_item_semana` no trae `producto_id`. ⚠ Al
    hacerlo, decidir qué pasa con los ítems de la competencia (sin `producto_id` nuestro) y recordar
    que los 39 kits no tienen EAN.
  - ⚠ **El share por mes del informe mezcla años**: POCION sale con 2,17 % en enero cuando su
    enero-2026 real es 4,56 %. La intranet usa año-mes por defecto.
  - ⚠ **Nielsen NO usa un nombre estable para nuestra marca** (2026-08-04). Además de `TONGOLE`
    apareció **`PCN POCION`**: un producto (`PCN POCION DEFENSA TOTAL ANTICASPA BOTELLA 450ML`,
    desde el 08/03/26) con ese nombre en **marca Y fabricante**. Como `bi_nielsen_marca_propia`
    solo lista `POCION`, **no contaba como marca nuestra** y el share propio salía subestimado.
    Se unifica en el loader con **`cargar_bi_datasets.ALIAS_MARCA`**, en las **dos** columnas
    (el grano de las dos MV incluye `fabricante`); `marca_origen` guarda el original. Otra
    variante = una línea ahí + recargar. **No** se usa una regla de prefijo «PCN»: fusionaría
    en silencio cualquier marca ajena que lo usara.
  - ⚠ **`bi_nielsen.periods` es VARCHAR y `min/max` sobre él MIENTE** (ordena alfabéticamente:
    `'1 sem 9-26 fin 01/03/26'` > `'1 sem 26-26 fin 28/06/26'`). Hizo creer que la serie de
    POCION se cortaba en marzo-2026 y que `PCN POCION` era un renombre; falso, POCION llega a
    junio. Usar `to_date(split_part(periods,'fin ',2),'DD/MM/YY')`, como hacen las dos MV.
  - 🔴🔴 **VIGENTE DESDE EL 2026-11-20: NIELSEN SEPARÓ FARMACIAS DE SUPERMERCADOS** (tercer
    cambio de markets). El export trae 3 × 3, uno por archivo y **sin combinado**:
    `SUPERMERCADOS COLOMBIA`, `FARMACIAS Areas Colombia`, `TOTAL CO ECOMMERCE`. Todo lo que este
    bloque dice del combinado, del derivado y de la jerarquía es **historia**. Medido en las 160
    semanas comunes: farmacias es **el mismo universo renombrado** (razón 1,0000) y e-commerce es
    idéntico al peso, pero 🔴 **`SUPERMERCADOS COLOMBIA` vale el 64,2 % del «supermercados» que se
    publicaba** (1.284.954 M vs 2.000.793 M; razón 0,68 → 0,61 por año, no es un factor) ⇒ **es otro
    universo y las cifras de supermercados anteriores a esa fecha NO son comparables**. Por eso
    entra con su nombre y **no** se le puso el alias del derivado. Qué llevaba dentro el universo
    viejo es pregunta para Nielsen.
    ⚠ Ya no hay `es_universo_total` (todos FALSE): el total es la suma de canales base.
    ⚠ La maquinaria del derivado **se dejó dormida, no se borró** (0 filas sin combinado), así que
    `v_nielsen_derivado_negativo` vacía **ya no prueba nada**.
    ⚠ **Un market que no esté en la semilla `bi_nielsen_market` se carga pero la intranet no lo
    muestra**: tras cada export, comparar `DISTINCT markets` contra la semilla. El cambio se aplicó
    **solo con el upsert de la semilla + la recarga** (sin recrear las MV ⇒ sin re-ejecutar el 24).
    ⚠ El nombre del archivo miente (`Shampoo (14).xlsx` trae TRATAMIENTOS); manda la columna.
    ⚠ La marca propia aparece **por primera vez en supermercados** en la semana del 2026-10-25
    (3 productos, 204.400 pesos). ⚠ `check_marts` §7n de la intranet tiene los nombres viejos
    cableados y exige universo total: en rojo hasta actualizarlo allí. Respaldo de la tabla
    anterior: `respaldos/bi_nielsen_antes_2026-11-20.parquet`. Detalle: `docs/dashboards_intranet.md` §11.3.
  - ⚠⚠ **EL CONJUNTO DE MARKETS NO ES ESTABLE: cambió dos veces en un mes.** El 2026-09-07
    **desapareció `NEW TOTAL COLOMBIA`** (la matriz pasó de 3×4 = 12 archivos a 3×3 = 9). Como ese
    era el canal de **supermercados**, ahora se materializa **`SUPERMERCADOS (derivado)` =
    combinado − farmacias** en `mv_nielsen_semana`. ⚠ Es **CALCULADO aquí, no medido por Nielsen**;
    se validó contra el market real mientras coexistían (99,23 % de celdas al peso) y la contención
    se re-verificó en el export nuevo: **0 negativos** en las 56.699 celdas de farmacias. `items` va
    NULL (un `COUNT(DISTINCT)` no se resta). Red de seguridad: **`v_nielsen_derivado_negativo`**,
    debe estar vacía — **revisarla tras cada carga**. ⚠ Esto **invirtió** la conclusión del
    2026-08-06 («no hace falta un derivado, ya existe»), que era correcta con los 12 archivos.
  - ⚠⚠ **El export del 2026-09-07 no lo puede leer openpyxl**: falla con `could not read stylesheet
    from None` en los 9 archivos, y **no están corruptos** (xlsx completos, magic PK, `_rels/.rels`
    presente). Los lee **calamine**; el loader prueba los dos (`_excel_tolerante`). `python-calamine`
    quedó declarado en `requirements.txt` — estaba instalado pero sin declarar.
  - ⚠ **La carpeta de Drive de Nielsen se mantiene a mano** (3 archivos por categoría): subir el
    export nuevo sin borrar el viejo duplica semanas y `mv_nielsen_semana` **dobla los valores en
    silencio** (agrega con GROUP BY), mientras `mv_nielsen_item_semana` sí falla por su índice
    único. El loader lo detecta y **aborta**; `python cargar_bi_datasets.py --dataset nielsen
    --seco` lo valida sin escribir (útil porque la carga tarda ~8,5 min y bloquea la tabla).
  - ⚠⚠ **El export de Nielsen es una VENTANA MÓVIL de 164 semanas y la recarga borra lo que se cae
    del borde** (medido 2026-08-04): el export del 30-jul iba de 2023-05-14 a 2026-06-28 y el del
    4-ago va de **2023-06-11 a 2026-07-26** — mismas 164 semanas, entraron 4 y **se perdieron las
    4 primeras de 2023**, porque `bi_nielsen` se recarga completa. Se acepta (el panel mira
    mercado, no serie larga). Si se necesita historia más allá de la ventana hay que pasar la
    carga a **acumulativa** (UPSERT por la clave natural), y es decisión de negocio.
    ⚠ Por esto **los importes de Nielsen NO se pueden fijar en un test** (la doc afirmaba lo
    contrario): farmacias pasó de 474.124.569.959 a **484.179.801.326** sin que nada esté mal.
    Fijar invariantes, no importes.
- ⚠ **LA LÍNEA DE PRODUCTO YA NO SALE DE `bi_lineas`** (2026-07-30, decisión de William). Sale
  del **árbol de categorías de Odoo** (`dim_producto.categoria`), normalizado en
  `v_lk_producto.linea`. Medido: Odoo cubre el **100,000 %** del valor en 2024, 2025 y 2026
  contra el 94,43 % del Excel, y trae la «Línea Control Caspa» que al Excel le falta entera
  (PCN32/33/36). **`bi_lineas` ya no la mira ningún objeto concedido a la intranet**; no se borra,
  pero antes de volver a engancharla leer el comentario largo de `v_lk_producto`.
  ⚠ Con el cambio **desapareció la «categoría de producto»** (SHAMPOO/MASCARILLA/…): solo existía
  en el Excel, el árbol de Odoo tiene 3 niveles y el ETL solo lee `id, default_code, name,
  categ_id` de `product.product`. **No deducirla del nombre**: un renombre le cambiaría la
  categoría sola. Vuelve si se añade un nivel al árbol de Odoo o etiquetas de producto.
- **`sql/marts/34_compras.sql` + `35_compras_dashboards.sql`** (hoja **COMPRAS**, aplicada
  2026-08-12). Referencia del negocio: el informe de Odoo *Contabilidad > reportes > asientos
  compras con OC*. ⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS** del 35.
  - **Compras en el hecho:** `in_invoice` 71.850 líneas / 17.875 docs + `in_refund` 2.526 / 642,
    desde **2024-06-01** (igual que ventas ⇒ la variación vs año anterior es limpia solo en 2026 vs
    2025; **2025 vs 2024 compara 12 meses contra 7**).
  - ⚠ **La base de una compra NO está en una sola clase**, al contrario que ventas (todo clase 4):
    inventario **14** (69.422 M) + gastos **52/53/51** (39.337 M) + costo **61** (1.262 M) + activos
    fijos **15/16/17** (3.813 M). Decisión: cuenta **todo lo que llega en un documento de proveedor**
    = **114.917 M**, y la base se define como «todo lo que no sea CxP/IVA/retención» (no una lista
    blanca: una cuenta de gasto nueva entra sola). `clase_codigo`/`grupo_codigo` se exponen para
    poder separar en el tablero.
  - **TRES LECTURAS, todas en COP y que NO se suman entre sí** (espejo de ventas), desde
    `v_impuestos_compra`: `compra_subtotal` (base) · `compra_subtotal_con_iva` (base + IVA **2408**)
    · `compra_total_pagado` (base + IVA − retenciones **2365** retefuente / **2367** reteIVA /
    **2368** reteICA = la CxP **2205** nacionales / **2210** exterior). La retención se le retiene al
    proveedor y se consigna a la DIAN por él: reduce lo que se paga, **no** lo que se compra.
  - ⚠ **18.509 de 18.517 documentos cuadran AL PESO (99,957 %)**. Los 8 que no concentran
    96.574.028 (0,084 %) y **no es un fallo del modelo**: son facturas de compra que además llevan
    movimientos de inventario dentro del mismo documento (`143510` transformación, `146535`
    tránsito, `613538` costo Kids). Se aíslan en **`v_compras_descuadre`**, como `v_nc_sin_asignar`
    en ventas. ⚠ 4 líneas de valor **0** dan `con_iva` NULL (factor indefinido sobre base 0); no
    afectan ninguna suma y **no se tapan con COALESCE** para no esconder la condición.
  - **ORDEN DE COMPRA:** `dim_orden_compra` (1.066: **925 confirmadas**, 135 canceladas, 5 borrador)
    + `dim_oc_linea` (2.215), de `purchase.order`. El enlace es
    `account.move.line.purchase_line_id` (**el único STORED**; `purchase_order_id` es computado) →
    `fact.oc_linea_id`/`fact.orden_compra_id`. ⚠ **MUCHOS A UNO**: 4.748 líneas del hecho apuntan a
    2.215 líneas de OC (facturación parcial) ⇒ agregar antes de comparar pedido vs facturado.
  - ⚠⚠ **SOLO EL 14,9 % DE LAS LÍNEAS DE COMPRA TIENE OC** (4.748 de 31.820). Por eso el informe de
    Odoo se llama «con OC»: el 85 % del gasto se contabiliza sin orden. El hecho cubre TODAS las
    compras y `tiene_oc` marca el subconjunto; **Lead Time y total de OC hablan de ese 15 %** y el
    tablero debe decirlo.
  - **Lead Time = `date_approve` → `effective_date`** (decisión de William: confirmación → llegada
    real). Poblado en **859 de 1.066 (81 %)**: mediana **13 días**, media 21,9, máx 208, **0
    negativos**. ⚠ Las 859 son **todas** de estado `purchase` (las canceladas nunca llegaron), así
    que el KPI se acota solo. **NO se rellena** con la fecha prevista ni con hoy: eso inventaría un
    lead time. `dias_vs_prevista` responde otra pregunta (puntualidad, no duración).
  - ⚠ **12 % de las líneas de base no tienen producto** (servicios, arriendos, honorarios) → caen en
    `'(sin producto)'`. Un arriendo no es un producto: no es un hueco de datos.
  - **4 MV** (`mv_compras_mes` 11.594 · `mv_compras_kpi_mes` 34 · `mv_compras_oc` 1.066 ·
    `mv_compras_recompra` 6.841). ⚠ `mv_compras_recompra` lleva columna **`nivel`** (proveedor /
    producto / proveedor_producto) y **sus niveles NO se suman**, igual que `mv_ventas_recompra`.
    ⚠ Los conteos de `mv_compras_kpi_mes` son `COUNT(DISTINCT)` y **no son aditivos**.
  - **Refresco en CADA tick** (no en el `:00`): salen del hecho, que sí cambia cada 15 min. Coste
    **medido 7,8 s** las cuatro sobre un tick ligero de ~96 s (+8 %) ⇒ `MVS_COMPRAS` va en
    `MVS_LIGERAS`. Ninguna deriva de otra: no hay orden que respetar.
  - **Poblar:** `python etl_dw_marts.py --dims` (trae las OC en cada corrida, son 1.066) y
    `python etl_dw_marts.py --backfill-compras` para enlazar las líneas ya cargadas (74.275 líneas,
    **45 s**, una sola vez; no lo corre el cron).
- **`sql/marts/38_tercero_contacto.sql`** (2026-09-29): **`v_lk_tercero_contacto`**, el puente
  **teléfono → tercero** (213.067 filas). ⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS.** No es una
  hoja de tableros: lo consume el **cargador de conversaciones de WhatsApp** de la intranet para
  saber quién de los que escribe ya es cliente. Se concedió **en vez de darle credenciales de Odoo**
  (el ERP entero y con escritura), que era lo que pedían.
  ⚠⚠ **ES EL PRIMER OBJETO CON DATO PERSONAL AL ALCANCE DE `intranet_ro`**: hasta este cambio el rol
  no llegaba a **ni una** columna de PII (`v_lk_tercero` excluye NIT/teléfono/email a propósito y
  `v_cartera` está negada por exponer el NIT). Su `GRANT` va en un bloque **aparte** del de lookups
  para que la próxima ampliación se piense con eso delante.
  ⛔ **No lleva la cédula** (decisión de William): con el `tercero_id` ya se une a `v_lk_tercero`, que
  trae nombre, ciudad y tipo de cliente. `dim_tercero` sigue negada.
  ⛔ **El cruce seguro es `terceros_con_este_telefono = 1`.** El **7,57 % de las LLAVES** (14.883 de
  196.549) apunta a más de un tercero, con un máximo de **15**: «tomar el primero» atribuye la
  identidad equivocada **en silencio**. Por eso la ambigüedad es una COLUMNA y no un comentario.
  ⚠ Ese 7,57 % es de llaves; **en filas son 31.401 de 213.067 = 14,74 %** (una llave ambigua aporta
  varias filas). Confundir las dos unidades es el error fácil.
  ⛔ **El filtro NO es `length >= 10`** —así lo pedía la solicitud— sino 10 dígitos exactos, o 12
  empezando por `57`. El laxo **fabrica llaves**: `right('3218200 EXT 8530', 10)` = `2182008530`,
  que parece un celular y no es ningún teléfono. Evita **1.069 (0,50 %)**: 480 de 11 dígitos
  (extensiones, `+1` de EE.UU.), 411 de 20 (**dos números concatenados**), 62 de 12 sin `57`, 116 de
  13-30. ⚠ Distintos de los **997 de menos de 10 dígitos**, que descarta cualquier filtro.
  ⚠⚠ **El cruce dará POR DEBAJO del 29 % que la intranet midió contra Odoo, y es lo esperado:** el
  ETL guarda **un solo** teléfono (`_fila_tercero` hace `phone or mobile`), y aunque `mobile` solo
  está en el 2,6 % de Odoo, se pierden ≈**3.340 terceros (1,5 %)**. Si diera mucho menos, investigar
  antes de dar la cifra por buena.
  ⚠ **No se hashea el teléfono**: el espacio de 10 dígitos se enumera en segundos, así que un hash
  sin secreto compartido es complejidad sin protección. La mitigación real es el alcance del `GRANT`.
  ⛔ **`agente_ro` del `20_agente.sql` NO EXISTE en la base** (el archivo nunca se aplicó; los únicos
  roles son `intranet_ro` y `postgres`). Aquí `intranet_ro` es correcto porque el consumidor es el
  **cron** de la intranet, por lotes y sin LLM. **Si pasa a ser un bot conversacional, se revisa**:
  ahí entran la inyección de prompt y la exfiltración, y toca el patrón del 20 (rol propio +
  whitelist + log de auditoría). Contrato en `docs/dashboards_intranet.md` §15.
- **Fases siguientes** (cada hoja añade sus MV aquí + su `GRANT`): cuentas clave/KAM → cartera
  (portar los buckets de mora que hoy calcula Power Query). Contabilidad, Ventas y Nielsen ya están.
  ⚠ **El margen bruto NO se puede hacer por la vía de ventas**: `dim_producto` no tiene
  `standard_price` ni ningún costo. Solo existe por la vía contable (`mv_contab_canal_mes`:
  ingresos grupo 41 − costos grupo 61).
  ⚠ Tres KPIs de contabilidad quedaron **fuera del v1 por falta de fuente**: el **desperdicio de
  materia prima no es derivable** (el DW no extrae `stock.move` ni manufactura) y los dos de
  **anticipos** necesitan que contabilidad indique el código PUC exacto. En Power BI los tres dan
  0,00, o sea que allí también están vacíos.

## Variables de entorno (en `.env`, NO versionado — usar solo nombres, nunca valores)
⚠ **La lista canonica es [`.env.example`](.env.example)** (creado el 2026-08-12 leyendo los
`os.getenv()` reales del codigo). Lo de aqui es el resumen; si divergen, manda el fichero.
- Odoo: `url`, `db`, `username_odoo`, `password`.
- PostgreSQL (Railway): `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, y los
  `RO_DB_*` del rol de solo lectura.
- Correo: `SENDER_EMAIL`, `SENDER_PASSWORD`. · API de reportes: `REPORTES_API_KEY`.
- Google Drive: `GOOGLE_CREDENTIALS_PATH` (ruta al JSON de service account).
- Marketing: `SUPERMETRICS_API_KEY` y `SUPERMETRICS_TEAM_ID` **ya estan puestas**;
  `SHOPIFY_SHOP_{PAIS}` + `SHOPIFY_CLIENT_ID_{PAIS}` / `SHOPIFY_CLIENT_SECRET_{PAIS}` (**una
  tienda por pais**) y `GA4_CREDENTIALS_JSON` / `GSC_CREDENTIALS_JSON` **no** (medido en el log
  del 2026-11-20: «ninguna tienda tiene credenciales»). Sin ellas `cargar_marketing.py` carga
  la TRM y el gasto, y deja la venta web vacia.
  ✅ **Corregido el 2026-12-22**: en el servicio `analisis_datos` de Railway SÍ están las de
  Colombia (`SHOPIFY_SHOP_CO` + el par de client credentials, con `read_all_orders`), medido con
  `railway run` y sin imprimir valores. En el `.env` local NO están.
  ⚠⚠ **Desde el 1-ene-2026 Shopify NO deja crear apps desde el admin de la tienda** (las de
  «Desarrollar apps», con token fijo). Las nuevas son del **Dev Dashboard** y dan client ID +
  secret: el loader los canjea en **cada corrida** por un token de **24 h**
  (`_shopify_token`, `POST /admin/oauth/access_token`, `grant_type=client_credentials`). Un
  token sacado a mano de esa app y pegado en `SHOPIFY_TOKEN_*` funcionaria un dia y fallaria
  al siguiente **en silencio**. `SHOPIFY_TOKEN_{PAIS}` se sigue aceptando solo para una app de
  antes de 2026; si estan las dos, manda el par. ⚠ La app y la tienda tienen que estar en la
  **misma organizacion** (`shop_not_permitted` si no): se crea desde el admin de CADA tienda.
  Pruebas en memoria: `python -m unittest tests.test_shopify_credenciales`.
  ⚠⚠ El sufijo de las de Shopify es el codigo de `marts.bi_marketing_pais`, que **no es
  ISO** (`RD`, no `DO`), y **faltar UNA aborta la fuente entera** a proposito: cargar 5 de 6
  tiendas y publicarlo como el total es un numero creible y falso.
  ⚠ `META_ACCESS_TOKEN` aparece en algunos `.env` y **el codigo no lo lee**.

## Convenciones
- Esquema crudo actual: `raw`. Objetivo del DW: `staging` (crudo) + `marts` (estrella).
- Clave primaria de las tablas sincronizadas = `id` natural de Odoo (BIGINT).
- Idempotencia vía UPSERT por `id`; el watermark vive en la columna `write_date` destino.
- `_pg_type` mapea tipos pandas→PG; default `VARCHAR(512)`, `TEXT` para columnas largas.

## Avisos / gotchas
- ⛔⛔ **UNA CONSULTA AD-HOC LARGA SOBRE `marts` PARA EL CRON Y LA INTRANET. FIJAR SIEMPRE
  `statement_timeout`.** Ocurrió el 2026-09-07: un `SELECT sum(...) FROM marts.v_ventas_producto`
  de análisis se quedó **3 h 11 m** vivo reteniendo un lock sobre `dim_cuenta`; detrás se encoló el
  **`ALTER TABLE marts.dim_cuenta ADD COLUMN IF NOT EXISTS …`** de `canonicalizar_puc` (2 h 25 m) y,
  tras él, **8 sesiones más** del cron y la intranet. **El DW estuvo parado 2,5 horas.**
  ⚠ Lo traicionero: un `ACCESS EXCLUSIVE` **en espera bloquea a todos los lectores que llegan
  después**, aunque el lector que corre sí sería compatible con ellos ⇒ una sola consulta lenta
  tumba la cola entera. Y el servidor **parece sano** (`SELECT 1` en 0,1 s): solo se cuelga lo que
  toca la tabla.
  **Diagnóstico:** `SELECT pid, pg_blocking_pids(pid), wait_event_type, now()-xact_start, query FROM
  pg_stat_activity WHERE state='active'` → el que tiene `pg_blocking_pids = []` y más antigüedad es
  la cabeza. **Solución:** `pg_cancel_backend(<pid>)` sobre esa cabeza; la cola se drena sola.
  **Prevención:** conectar con `options='-c statement_timeout=<ms>'`, como hace `conciliar_shopify.py`.
  ⚠ **NO** ponerlo en `classes/db_loader.py`: lo usan el ETL y los cargadores, que tienen consultas
  legítimamente largas.
- `date` / `invoice_date` aterrizan como `VARCHAR(512)` (Odoo los devuelve string y
  `_pg_type` solo convierte a TIMESTAMP los dtypes datetime64 reales).
- `preparar_y_cargar` NO añade columnas de auditoría `_loaded_at` / `_source_file`
  (sí lo hace `cargar()`, ruta no usada por el ETL del DW).
- El ETL del DW (`etl_dw_marts.py`) tiene reintentos (502 Odoo + reconexión BD); el sync raw
  archivado no los tenía.
- El watermark `write_date` no detecta hard-deletes; por eso el DW se **recrea** (`--rebuild`) ~2×/mes.
  ⚠⚠ **(2026-11-17) y no bastaba: el balance de la empresa 8 descuadró 123 MM** (lo cazó el vigía del
  almacén de la intranet, `check_marts` §4). El libro del hecho tenía **17 asientos cuyas líneas no
  sumaban cero** (Odoo no deja publicar uno así: el fallo es siempre de la carga). Dos causas:
  1. **`cargar_hecho` paginaba por `offset`** sobre un conjunto que cambia mientras se lee: un asiento
     que sale de `posted` entre dos páginas corre todo hacia atrás y las filas de la frontera **no se
     leen nunca**, sin error. Faltaban pares de líneas con ids consecutivos, cargadas en el rebuild del
     2-nov — o sea que **el rebuild también se las saltaba**. Ahora pagina **por clave**
     (`id > el último leído`). ⚠ Cualquier bucle nuevo sobre un modelo vivo de Odoo, igual.
  2. **El incremental nunca borraba**: al editar un asiento publicado Odoo borra líneas y crea otras, y
     el watermark solo ve las nuevas (FACTU4062: 10 líneas en el hecho, 5 en Odoo). Ahora
     `cargar_hecho(..., reconciliar=True)` deja en el hecho **exactamente** las líneas publicadas de
     cada asiento del lote (`reconciliar_asientos`), y `quitar_asientos_no_publicados` saca los que
     pasaron a borrador o se cancelaron (por la cabecera: el incremental pide `parent_state=posted` y
     ya no los veía).
  Red de seguridad en el **cierre**: `resincronizar_descuadrados` rehace desde Odoo cualquier asiento
  del año que no sume cero (~4 s; casi siempre 0) y avisa con `ERROR` si sigue descuadrado después,
  que ya no sería la carga. Lo que **sigue** necesitando el rebuild: un asiento borrado ENTERO entre
  dos corridas (en el hecho sigue cuadrado). Pruebas en memoria: `python -m unittest tests.test_cargar_hecho`.
- `virtual-env/` está commiteado por error (está en `.gitignore`); no editarlo.
- DW: cargar **por año** (el `id` de Odoo NO sigue el orden de fecha; `id asc` deja años parciales).
- DW: las empresas 1 y 8 pueden tener **PUC distinto** (al crear PCN cambiaron cuentas) → validar y
  agregar el estado de resultados **por empresa**, nunca mezclando ambas.
- `marts.fact_movimiento_contable._loaded_at` ya usa hora **Colombia** (`America/Bogota`).
- **Refresco de dimensiones: SIEMPRE por páginas.** Un `search_read` sin `limit` de `res.partner`
  (~206k con contacto/etiqueta/padre) hace que Odoo **corte la respuesta a medias** →
  `http.client.IncompleteRead`. `refrescar_dimensiones` pagina con `PAGINA`. No quitar el paginado
  "porque cabe": el payload creció al añadir campos y quedó al filo.
- **`IncompleteRead`/`BadStatusLine` heredan de `http.client.HTTPException`, NO de `OSError`** → hay
  que nombrarlas explícitamente en el `except` de `Odoo._exec` o el ETL muere sin reintentar.
- **Self-heal de dimensiones (`asegurar_dims_hecho`):** las dims/catálogos se cargan UNA vez al inicio;
  algo CREADO en Odoo mientras corre el ETL (tercero/producto/cuenta/diario/centro nuevo…) no está en
  su dim → viola la FK del hecho (pasaba con terceros en `--rebuild`, ~1h). Antes de cada `upsert` del
  hecho, `asegurar_dims_hecho` mira las columnas FK del DataFrame ya construido y trae de Odoo **solo
  los ids faltantes** de CADA dim (tercero/producto/vendedor/cuenta/diario/empresa/centro_costo +
  genera `dim_fecha`), reutilizando los mismos row-builders de `cargar_catalogos_pequenos`. Corre
  siempre (incremental y full/rebuild); el hueco normal es 0 → sin lecturas extra. La red de
  aislamiento fila-a-fila del `upsert` queda como último recurso.
- **Geografía del cliente (2026-10-10, `39_tercero_geo.sql`) →
  [docs/georreferenciacion_clientes.md](docs/georreferenciacion_clientes.md).** Tres trampas:
  (1) el DANE va en `res.city.zipcode` y **no** en `codigo_municipio`, que pierde el cero inicial
  ('5001'); (2) `is_company` **no** separa negocio de consumidor (83 % de los mayoristas en False):
  la regla `es_listable` (NIT o canal mayorista/distribuidor) vive en `v_tercero_geo_base` y en
  ningún otro sitio; (3) `_fila_tercero` **no emite** las llaves geográficas si no recibe `geo`,
  porque `upsert` escribe todas las columnas y un llamador que lo olvidara las borraría.
  ⛔ Las coordenadas de Google Geocoding **no se pueden guardar más de 30 días** (sus términos).
- **La receta de aplicar DDL de `GUIA_OPERACION.md §2.3` falla**: `DBLoader().get_connection()` es
  un **context manager**, así que es `with DBLoader().get_connection() as c:` (medido 2026-10-10).

## PENDIENTES del DW (retomar aquí)
- Carga inicial `--full` (TRUNCATE + todos los años) — al terminar, **validar**:
  estado de resultados PCN (empresa 8) 2026 vs reporte Odoo (grupos 41/42/51/52/53/61, exacto),
  conteos por año = Odoo, `tipo_cliente` poblado, `fecha` DATE, partida doble.
- ✅ HECHO: `nivel_movimiento` etiqueta canónica completa (41/42/47/51/52/53/54/57/59/61/62/7x;
  `09_nivel_movimiento.sql` aplicado, 0 cuentas P&L en NULL) + roles de planes derivados de Odoo.
- ✅ HECHO: `dim_centro_costo` **100% Odoo** (`account.analytic.account`: `codigo`/`nombre`/`plan`/
  `activo`/`empresa_id`); se eliminaron `adm_vtas`/`origen`/`tipo` (venían del Excel `CC`, no existen
  en Odoo). `10_centro_costo_odoo.sql` aplicado. **Regla: nada en el DW se alimenta de fuentes locales.**
- ✅ HECHO: canonicalización PUC (`11_puc_canonico.sql` + `canonicalizar_puc`): `dim_cuenta` con
  `cuenta_canonica_id`/`codigo_canonico`/`nombre_canonico` (no destructivo, hecho intacto); 401 grupos,
  423 cuentas colapsadas. Docs en `docs/MODELO_ESTRELLA.md` §10.
- ✅ **HECHO (verificado 2026-07-31) — YA ESTÁ DESPLEGADO EN RAILWAY.** Estuvo pendiente: el cron
  corría el código anterior, que cada tick hacía `TRUNCATE` del puente NC repoblándolo solo por
  conciliación, y `marcar_reversos` desmarcaba lo que ponía `marcar_reversos_puente` ⇒ los arreglos
  aplicados a mano se revertían en la siguiente hora (comprobado 2026-07-28/29). **Ya no.**
  Evidencia medida en la base: `map_nc_factura` tiene **2.056 enlaces por `reversed_entry`** (el
  código viejo solo dejaba `conciliacion`), `map_nd_factura` **existe con 21 filas**, `es_reverso`
  está marcado en **20.379** líneas y `bi_mv_refresh` refresca cada pocos minutos. Si vuelves a
  dudar, la comprobación es un `SELECT metodo_enlace, count(*) FROM marts.map_nc_factura GROUP BY 1`:
  si solo sale `conciliacion`, el cron habría vuelto al código viejo.
- ✅ HECHO (2026-07-29): **hoja de CONTABILIDAD de los tableros** — `26_contabilidad_dashboards.sql`
  aplicado (`v_dim_cuenta_bi` + 7 MV + `bi_pyg_renglon`/`bi_tasa_renta` + `v_lk_cuenta`), `GRANT` en
  `24_rol_intranet.sql`, y `MVS_CONTAB` en `refrescar_mv_dashboards.py` (solo el tick `:00`).
  Verificado al peso contra el informe y con el balance cuadrando (`ACTIVO = PASIVO + PATRIMONIO +
  resultado`, diferencia 0,00 en la empresa 8). ⚠ Portadas a SQL las **14** columnas calculadas DAX de
  `dim_cuenta` —no las 5 que decía el plan— como **VISTA** (`v_dim_cuenta_bi`), no como columnas
  materializadas: el `upsert` del ETL no las mantendría y cada cuenta nueva entraría en NULL.
  Detalle en la sección de dashboards y en `docs/dashboards_intranet.md` §9.
- ✅ HECHO (2026-07-30): **hoja de VENTAS completa** — `27_ventas_dashboards_fase2.sql` aplicado
  (`mv_ventas_kit_mes`, `mv_ventas_cliente_primera`, `mv_ventas_recompra` + las semillas
  `bi_producto_lanzamiento` y `bi_ciclo_vida`), `v_lk_producto` con `linea`/`linea_categoria` y
  `v_lk_tercero` con `zona` en `24_rol_intranet.sql`, y las 3 MV en `MVS_VENTAS`. Cuadres verificados:
  SHOPIFY 2026 = 6.774.546.547 (= los «$6,75 mil M» de la hoja *Pagina Web*), presupuesto por zona
  de junio = 2.400.000.001 (= el total del informe, exacto), valor de kits idéntico por las dos vías.
  Detalle y todas las mediciones en `docs/dashboards_intranet.md` §10.
  ⏳ **Le falta dato del negocio**: las fechas de lanzamiento de los productos y kits que no están en
  la captura, y confirmar los cortes 18/36 meses de `bi_ciclo_vida`.
  (Lo de «añadir PCN32-36 al Excel de líneas» ya NO aplica: la línea sale de Odoo y los cubre.)
- ✅ HECHO (2026-07-30 b): **hoja de NIELSEN** — `28_nielsen_dashboards.sql` aplicado
  (`mv_nielsen_semana` 158.979 filas + `mv_nielsen_item_semana` 573.013 + las semillas
  `bi_nielsen_market` y `bi_nielsen_marca_propia`), `GRANT` en `24_rol_intranet.sql`, y
  `MVS_NIELSEN` solo en el tick `:00` (el dato es semanal). Cuadra al segundo decimal con el
  informe. ⚠ Seis trampas medidas, todas en `docs/dashboards_intranet.md` §11: los 4 markets
  **no se suman** (el total del informe está inflado ~27 %), Supermercados no trae valor,
  la marca propia solo está medida en 2 universos y desde dic-2024, `dist_num` es un %
  por ítem, el UPC no casa con ningún código propio, y el share por mes del informe
  mezcla años (2,17 % contra el 4,56 % real).
- ✅ HECHO (2026-07-30 c): **la línea de producto pasa de `bi_lineas` a ODOO**. Cobertura del
  94,43 % al **100,000 %** en los tres años, y aparece la «Línea Control Caspa» que al Excel le
  faltaba (PCN32/33/36). ⚠ Se retira el pendiente de «añadir PCN32-36 al Excel»: ya no aplica.
  ⚠ Desapareció el eje «categoría de producto»: solo existía en el Excel y el árbol de Odoo no
  llega a ese detalle. Si el negocio quiere recuperarlo, hay que añadir un nivel al árbol de
  Odoo (o etiquetas de producto) y que el ETL las traiga.
- DQ: cuentas usadas con `clase_codigo`/`grupo_codigo` nulo o inesperado.
- **Ventas desde el DW (proyecto por fases):**
  - ✅ Fase 1: `v_ventas_producto` (netas, grano producto, comercial). Aplicada y validada (empresa 8 2026).
  - 🟡 Fases 2–4 (código escrito, **falta aplicar DDL + poblar**): `15_dims_ventas.sql`/`15b_kits.sql`/
    `16_mapeos_ventas.sql` + `etl_dw_marts.py` (dims enriquecidas + `cargar_kits`) + `cargar_mapeos.py`.
    Correr: aplicar DDL 15/15b/16 → `python etl_dw_marts.py --dims` (⚠ refresca ~206k terceros, minutos)
    → `python cargar_mapeos.py`.
  - ✅ Fase 5 (validada): `python validar_ventas.py` concilia `v_ventas_producto` vs `base_ventas`
    (CLEAN DATA). Alinear 3 cosas: combinar empresas + fecha de factura + producto comercial.
    **Destapó un bug de `es_reverso`** (se excluían facturas de factoring/NC-parcial marcadas
    `payment_state='reversed'` como si fueran anuladas): corregido (ver `marcar_reversos`).
    Histórico del cuadre **contra el BRUTO**: −5,1% (con el bug) → −0,0% (tras el fix) → −1,1% (al
    pasar a `fecha_venta`) → −1,3% (2026-07-28).
  - ⚠⚠ **CORREGIDO 2026-07-31 — EL SIGNO ESTABA AL REVÉS, Y ERA CULPA DEL SCRIPT.** `FILES_2026`
    solo traía los 3 ficheros de VENTAS y **no el de notas crédito**, que en 2026 va aparte
    (`Ventas_Febrero_2026_Julio_2026.csv`, −2.852,9M). Medido: esos 3 tienen **0 filas negativas y
    0 documentos RINV/RFEX/RPOS** ⇒ son BRUTO puro (al revés que 2024-25, donde el pipeline
    netificaba dentro de la fila de la factura). Así que se comparaba el NETO del DW contra el
    BRUTO del Excel. Con el fichero incluido (ene-jul, medido 2026-07-31 10:23):
    Excel bruto 55.165.069.210 − NC 2.852.867.976 = **Excel NETO 52.312.201.234** vs
    **DW 54.376.881.626** ⇒ **el DW está +3,9% POR ENCIMA**, no por debajo. El propio script
    imprime ahora las dos cifras (+3,9% neto / −1,4% bruto) para que no vuelva a confundirse.
    ⚠ Prueba de que el fichero de NC es complemento y no solapamiento: 52.312.201.234 coincide
    **AL PESO** con el total de `exploded_data`, que se construye por separado.
    ⚠ **Comparar «cuánta NC resta cada lado» NO es manzana con manzana**: ante una anulación total
    el Excel **netea** (deja la factura y le resta la NC) y el DW **la saca entera** (`es_reverso`
    marca las dos), así que el DW resta −273,9M contra los −2.852,9M del Excel sin que sea un
    error. Lo comparable es el NETO.
    ⚠ Buena parte del +3,9% es **timing**: los CSV son fotos (Enero-Mayo del 18-jun, Junio del
    6-jul) y el DW carga cada 15 min. Y el desglose MENSUAL está contaminado porque el Excel
    atribuye la NC a **su propio mes** (marzo sale +16%), que es justo el error que `fecha_venta`
    corrige: **el juez es el anual**.
  - En años **CERRADOS** el DW sí queda por debajo del manual, y poco: **2024 −0,68%** (18.622,2M
    vs 18.750,2M) y **2025 −0,59%** (82.417,4M vs 82.907,8M), medido contra `exploded_data`. El
    manual queda arriba porque su cruce de NC saca el nº de factura con una regex que **solo cubre
    la serie `FEVY`** (`archivado/Notas credito.ipynb`): las NC contra `FVE`/`POS`/`FEX` nunca se
    aplicaron. Orden verificado en 2025: **manual 82.907,8M > Odoo 82.686,0M > DW 82.417,4M**.

## Reglas de trabajo
- NO ejecutar el cron, ni conectarse a Odoo/Postgres en vivo, sin que el usuario lo pida.
- NUNCA exponer valores de `.env`; referenciar variables por nombre.
- Antes de tocar el ETL, leer `docs/ARQUITECTURA_DW.md` (estado actual + plan por fases).
- Roadmap del DW: empezar por ventas + contable; ver fases en `docs/ARQUITECTURA_DW.md`.
