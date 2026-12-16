# Dashboards de la intranet — contrato de datos

Este documento es el **contrato** entre este repo (datos) y el repo de la app
(`proyecto pocion/intranet`, app `apps/dashboards`).

## ⭐ DIRECCIÓN DEL PROYECTO: la intranet reemplaza a Power BI

**Decisión tomada: los tableros dejan de vivir en Power BI y pasan a la INTRANET**,
una **app interna de la compañía**, presentando los reportes como **HTML dinámico**
(gráficos web con ECharts, filtros que consultan la BD en vivo).

Qué implica, y por qué se ha construido lo que se ha construido:

- **Power BI queda como fuente TRANSITORIA**, no como destino. El modelo
  `DASHBOARD POCION` y sus docs (`guia_bi_reporting.md`,
  `bi_conexiones_marts.md`, `bi_refresco_gateway.md`) siguen siendo válidos
  mientras dure la migración, pero **no se invierte en ampliarlos**: lo nuevo se
  hace para la intranet.
- **La lógica de negocio baja al SQL.** Todo lo que hoy es una medida DAX o un
  paso de Power Query tiene que quedar en el DW (vistas, MV, columnas del hecho),
  porque la intranet solo hace `SELECT`. Ejemplos ya portados: la exclusión de
  notas débito (era un filtro DAX), el mes de la nota crédito (`fecha_venta`), el
  cruce ventas vs presupuesto por categoría (era un join manual).
- **Por eso existen las vistas materializadas** (§1): un tablero web consulta en
  vivo en cada carga, mientras Power BI importaba y agregaba en memoria.
- **Por eso existe el rol `intranet_ro`** (§6): la app necesita un acceso de solo
  lectura, mínimo y auditable, en vez de un `.pbix` en el PC de alguien.
- **Sin dependencia de licencias ni de un PC encendido**: desaparecen el techo de
  refrescos de Power BI Pro (8/día) y el gateway. El cron del DW corre cada
  15 min y la intranet ve los datos frescos sin intermediarios.

> **Regla del proyecto**: todo lo de base de datos (DDL, vistas materializadas,
> roles, refresco) vive **aquí** y se documenta **aquí**. La intranet solo hace
> `SELECT`. Los dos repos no se mezclan.

---

## 1. Por qué existen vistas materializadas

Power BI **importa** los datos y los agrega en memoria. Un dashboard web
consulta **en vivo** cada vez que alguien abre la página. Y `marts.v_ventas_bi`
es una vista sobre `v_ventas_explotada` (window functions) sobre
`v_ventas_producto` (7 joins): se reconstruye entera —910k filas— en **cada**
consulta.

Medido en producción el **2026-07-28** (~910.423 filas):

| Consulta | Sobre las vistas | Sobre las MV | Mejora |
|---|---|---|---|
| Ventas por mes del año en curso | **6.892 ms** | 318 ms | 22× |
| Top 10 clientes del año | **8.277 ms** | 712 ms | 12× |
| Serie diaria del mes | — | 208 ms | — |
| Ventas vs presupuesto 2026 | — | 273 ms | — |
| Top 10 productos del año | — | 357 ms | — |

*(Los tiempos "después" incluyen ~200 ms de latencia de red del proxy público de
Railway desde un portátil; el trabajo real de base de datos es bastante menor.)*

Con 5–6 paneles por página, el escenario "antes" son ~40 s de CPU de base de
datos **por cada usuario que entra al tablero** — exactamente lo que tumbaría el
servidor.

---

## 2. Objetos expuestos (fase 1 — hoja de Ventas)

DDL: [`sql/marts/23_mv_dashboards.sql`](../sql/marts/23_mv_dashboards.sql).
Permisos: [`sql/marts/24_rol_intranet.sql`](../sql/marts/24_rol_intranet.sql).

### Vistas materializadas

> ⚠⚠ **`mv_ventas_mes` se llama «mes» y desde el 2026-12-16 su grano es el DÍA.** La venta
> diaria por producto o línea no existía en ningún objeto concedido a la intranet
> (`mv_ventas_dia` tiene día y no producto) y negocio la pidió para comparar dos promociones.
> Crece un 2 % (1.032.695 → 1.052.987 filas) porque un cliente casi nunca compra el mismo
> producto dos días del mismo mes; una vista aparte costaría ~15 s más por tick y no podría
> filtrar por cliente. Nadie tuvo que cambiar: todos suman sobre `fecha_mes`/`periodo_aaaamm`.
> **Cómo se cambia el DDL de esta vista sin cortar los tableros:**
> `python migrar_ventas_mes_con_dia.py` construye al lado, compara al céntimo e intercambia el
> nombre (`--revertir` vuelve atrás; `--limpiar` borra la anterior). Ejecutar el `23` a secas
> hace `DROP … CASCADE` y se lleva `mv_ventas_presupuesto_mes` y `mv_clientes_geo_mes`.

| Objeto | Grano | Filas | Para qué |
|---|---|---|---|
| `marts.mv_ventas_dia` | fecha × empresa × cliente × vendedor × categoría × país × equipo | 176.979 | series temporales (evolución diaria, MTD, acumulados) |
| `marts.mv_ventas_mes` | **día** (`fecha`) × empresa × cliente × vendedor × **producto** × categoría × país × equipo | 1.052.987 (2026-12-16) | desgloses y top-N (cliente, producto, vendedor, categoría, país), por mes **y por día** |
| `marts.mv_ventas_kpi_mes` | mes × empresa × categoría | 296 | conteos **distintos**: facturas, clientes, líneas |
| `marts.mv_presupuesto_mes` | mes × cliente × canal × zona × ejecutiva × **nivel** | 347 | presupuesto comercial tipado |
| `marts.mv_ventas_presupuesto_mes` | mes × **categoría** | 360 | **ventas vs presupuesto** (cumplimiento) |

Medidas en las tres primeras: `venta` = `SUM(venta_componente)`,
`unidades` = `SUM(cantidad_componente)`.

### ⭐ Filtrar por categoría cruzando presupuesto y ventas

La categoría del presupuesto es **`canal`**, ⚠ **NO `categoria_cliente`** (esa columna es el **NIVEL**
del cliente — `DIAMOND`/`SILVER`/`GOLD` — y viene vacía en 302 de las 347 filas; se conserva con ese
nombre para no romper nada, pero no es una categoría).

`mv_presupuesto_mes` expone ahora **`categoria`** = `canal` normalizado con `marts.map_categoria`, o sea
**el mismo vocabulario que `mv_ventas_*.categoria`**. Con eso los dos lados son directamente
comparables y el filtro por categoría es único para todo el tablero.

`marts.mv_ventas_presupuesto_mes` ya trae el cruce hecho:
`periodo_aaaamm, anio, mes, categoria, venta, presupuesto, presupuesto_con_iva, cumplimiento_pct, falta`.
Es un **`FULL OUTER JOIN`**: una categoría con presupuesto y sin ventas (o al revés) **sigue
apareciendo** — es justo lo que el negocio necesita ver. `cumplimiento_pct` y `falta` son `NULL` cuando
no hay presupuesto (p. ej. 2024-2025, o la categoría `Proveedores`).

⚠ Tres asimetrías al leerla: el presupuesto es **solo 2026**; **no tiene empresa** ⇒ `venta` suma las
DOS (HFA + PCN) y no se puede filtrar por empresa aquí; y `venta` está atribuida por **`fecha_venta`**
⇒ esta MV **no** admite `?date_basis=factura`.

### Vistas de lookup (nombres descriptivos)

| Objeto | Contenido |
|---|---|
| `marts.v_lk_tercero` | `tercero_id, nombre, tipo_cliente, ciudad, departamento, pais, cliente_padre` |
| `marts.v_lk_producto` | `producto_id, codigo, nombre, nombre_comercial, etiqueta, categoria, es_kit` |
| `marts.v_lk_vendedor` | `vendedor_id, nombre` |
| `marts.v_lk_empresa` | `empresa_id, nombre` |

`v_lk_tercero` **excluye a propósito** `identificacion` (NIT), `telefono`,
`email` y `etiqueta`: un tablero de ventas no necesita datos personales de
208.802 terceros. `v_lk_producto.etiqueta` = `nombre_comercial` si existe, si no
el nombre técnico — es lo que se pinta en los gráficos.

### Bitácora

`marts.bi_mv_refresh` (`mv_name`, `refreshed_at`, `filas`, `duracion_ms`, `ok`,
`error`). La intranet la lee para dos cosas: **invalidar su caché Redis**
(`MAX(refreshed_at)` como versión) y mostrar *"datos actualizados hace X"*.

---

## 3. Reglas de uso (importantes)

1. **El valor siempre se suma con `venta`** (deriva de `venta_componente`).
   ⚠ **Nunca** usar `cantidad_neta` del origen: es de nivel **KIT** y se repite
   en cada fila de componente. Inflaría ~30% (42.810 M correcto vs 55.753 M
   inflado, empresa 8, 2026). En las MV ya no está expuesta: usar `unidades`.
2. **`facturas` NO es aditivo.** Es un `COUNT(DISTINCT factura_id)` al grano
   exacto de cada MV; sumarlo al agrupar más grueso da un número inflado. Para
   conteos por mes usar `mv_ventas_kpi_mes`, que los calcula a su propio grano.
3. **⚠ HAY DOS FECHAS Y EL INFORME USA `fecha_factura`.** Esto es lo más fácil de
   equivocar de toda la hoja.

   | Atribución | Columnas en las MV | Significado |
   |---|---|---|
   | **`fecha_factura`** (por defecto) | `fecha_factura`, `periodo_factura_aaaamm`, `anio_factura`, `mes_factura` | mes de emisión del documento |
   | `fecha_venta` | `fecha`, `periodo_aaaamm`, `anio`, `mes` | la NC resta en el mes de **su factura original** (`19_nc_factura.sql`) |

   `docs/guia_bi_ventas.md` dice que la relación activa con el calendario es
   `fecha_venta`, pero **en el modelo real de Power BI la activa es
   `fecha_factura`** (la de `fecha_venta` está marcada inactiva). O sea: todo lo
   que el negocio ve hoy está atribuido por **fecha de factura**.

   Comprobado contra el informe el 2026-07-28 — por `fecha_factura` los meses de
   2026 cuadran **al peso**:

   | Mes | Informe Power BI | Por `fecha_factura` | Por `fecha_venta` |
   |---|---|---|---|
   | ene | 7.943.994.410 | **7.943.994.410** ✓ | 7.892.709.068 |
   | feb | 7.939.146.002 | **7.939.146.002** ✓ | 7.936.936.571 |
   | mar | 7.870.065.104 | **7.870.065.104** ✓ | 7.297.035.216 |
   | abr | 8.986.842.524 | **8.986.842.524** ✓ | 9.639.825.116 |
   | may | 7.163.682.804 | **7.163.682.804** ✓ | 7.199.544.615 |
   | jun | 7.162.634.966 | **7.162.634.966** ✓ | 7.173.102.550 |

   La diferencia llega al **7 % en un mes** (marzo) aunque el total anual sea casi
   igual. Por eso el grano de las MV incluye **las dos** fechas —cuesta +0,04 %
   de filas, porque solo 952 de 910.802 líneas tienen fechas distintas—.

   ⚠ **CORREGIDO 2026-07-29**: la intranet **ya NO expone `?date_basis=`**. Por
   decisión de William («para todo se usará `fecha_venta`, que es la columna que se
   ajustó») los tableros de ventas usan **siempre `fecha_venta`**, y el endpoint
   devuelve **400** si llega ese parámetro (commit `1bb9628` de la intranet). Las
   columnas de factura se conservan en el grano para poder auditar, pero ningún
   tablero las consulta. **La contabilidad es otra base**: se atribuye por **fecha
   contable** (`fecha_key`), ver §9.

   Si alguna fecha llegara nula, las columnas de factura hacen
   `COALESCE(fecha_factura, fecha_venta)`: así una línea nunca desaparece —con su
   valor— en silencio. Hoy no hay nulos en ninguna de las dos.
4. **Centinelas en vez de NULL.** Los ids nulos van a `-1` y los textos a
   `'(sin categoria)'`, `'(sin pais)'`, `'(sin equipo)'`. Es requisito del índice
   único que exige `REFRESH ... CONCURRENTLY` (en un índice único los NULL se
   consideran distintos entre sí, así que no garantizarían unicidad). Un `-1`
   simplemente no casa en el `LEFT JOIN` con el lookup ⇒ la intranet lo pinta
   como "(sin …)".
5. **`linea_id` no es único** en el origen (NC prorrateadas + kits explotados).
   En `mv_ventas_kpi_mes`, `COUNT(DISTINCT linea_id)` sí da las líneas reales de
   factura (para "promedio de ítems por factura").

## 4. Limitaciones de los datos de origen

Afectan a lo que la hoja de Ventas puede mostrar y hay que tenerlas presentes al
diseñar los gráficos:

- **Presupuesto solo de 2026** (`2026-01-01` … `2026-12-02`) ⇒ no se puede
  comparar presupuesto de años anteriores.
- **El presupuesto no tiene columna de empresa** ⇒ no se puede separar por
  empresa (HFA / PCN Poción). Al comparar contra ventas hay que sumar las dos
  empresas o documentar el supuesto.
- 10 de 348 filas de presupuesto no traen importe; 1 no trae fecha (se excluye).
- `bi_presupuesto.unnamed_8` está **100% vacía** y `unnamed_9` no se usa (igual
  que en el modelo de Power BI) ⇒ no se exponen.
- **Las ventas empiezan el 2024-06-01** ⇒ el YoY 2026 vs 2025 es completo, el
  2025 vs 2024 es parcial.
- Todas las tablas `marts.bi_*` son **`VARCHAR(512)`** (el auto-DDL de
  `DBLoader` deriva los tipos del Excel y todo llega como texto). Las MV las
  tipan una sola vez. Casts verificados contra los datos reales: 0 valores que no
  parseen. **Si cambia el Excel de origen, revalidar** antes de refrescar.

## 5. Refresco

Módulo: [`refrescar_mv_dashboards.py`](../refrescar_mv_dashboards.py).

Lo llama **`run_dw.py`** al final de **cada corrida del cron, que ahora es cada 15
minutos** (`*/15 * * * *`), después del incremental **y** del rebuild para que
recoja ambos. Envuelto en `try/except`: si un tablero no se puede refrescar, el ETL
igual termina bien y el fallo queda registrado en `marts.bi_mv_refresh`.

⚠ Consecuencia para la caché de la intranet: `MAX(refreshed_at)` cambia **4× más
seguido**, así que la caché se invalida cada 15 min en vez de cada hora.

⚠ Frescura desigual dentro de la hora: en los ticks `:15/:30/:45` el ETL corre en
modo **ligero** (solo dimensiones + hecho nuevo). Las líneas cargadas en esos ticks
llegan **sin `categoria`, sin `es_reverso` y sin el puente NC/ND resuelto** hasta el
tick `:00`. En la práctica: una factura de los últimos ≤45 min puede aparecer en
`'(sin categoria)'`, y una nota crédito recién emitida puede restar en su propio mes
hasta el cierre de la hora.

```bash
python refrescar_mv_dashboards.py                    # todas
python refrescar_mv_dashboards.py --mv mv_ventas_dia # una sola
python refrescar_mv_dashboards.py --no-concurrente   # si alguna nunca se pobló
```

Duraciones medidas (2026-07-29): `mv_presupuesto_mes` 0,2 s ·
`mv_ventas_kpi_mes` 11,4 s · `mv_ventas_dia` 15,7 s · `mv_ventas_mes` 23,4 s ·
`mv_ventas_presupuesto_mes` 0,3 s → **~53 s en total** (medido desde una máquina
local; el `REFRESH` es trabajo del servidor, así que en Railway es parecido). Con
el ETL en **~26 s** en Railway, un tick de 15 min cierra en ~1,5 min: holgado.

⚠ `mv_ventas_presupuesto_mes` se refresca **siempre al final**: lee de
`mv_ventas_mes` y de `mv_presupuesto_mes`, así que si se adelanta mostraría el cruce
contra datos viejos.

Dos detalles que importan:

1. `REFRESH MATERIALIZED VIEW CONCURRENTLY` **no puede correr dentro de una
   transacción** → la conexión va en `autocommit`. `CONCURRENTLY` es lo que
   permite que la intranet siga leyendo mientras se refresca; sin él la vista
   queda bloqueada y los tableros se congelan.
2. `CONCURRENTLY` exige que la vista **ya esté poblada** y tenga índice único. Si
   falla por eso, el módulo reintenta automáticamente sin `CONCURRENTLY`.

## 6. Conexión desde la intranet

Rol **`intranet_ro`** (`LOGIN`, sin privilegios por defecto). Verificado el
2026-07-28: lee los 9 objetos de arriba y recibe `permission denied` en
`fact_movimiento_contable`, `dim_cuenta`, `dim_tercero`, `v_ventas_bi`,
`v_cartera`, `bi_nielsen`, y en cualquier intento de `CREATE`, `INSERT` o
`REFRESH`.

La contraseña **no está en el repo**. Se asigna aparte:

```sql
ALTER ROLE intranet_ro PASSWORD '<generada>';
```

y se pone en la variable del servicio de la intranet en Railway:

```
MARTS_DATABASE_URL=postgresql://intranet_ro:<pass>@<host>:<puerto>/railway?sslmode=require
```

## 7. Pendiente / fases siguientes

Cada hoja nueva añade sus MV aquí y su `GRANT` en `24_rol_intranet.sql`
(**nunca** sobre las tablas base):

- **Nielsen** — MV sobre `bi_nielsen` (573k filas, todo `VARCHAR`: hay que tipar
  `vtas_valor`, `vtas_unds`, `dist_num` y parsear la fecha desde `periods`).
- ~~**Cuentas clave / KAM**~~ — **hecha** el 2026-07-31: ver §12.
- **Cartera** — portar a SQL los buckets de mora que hoy calcula Power Query
  (`DIAS ATRASO`, `RANGO MORA`: Corriente/Próximo/11-30/31-60/61-90/90+).
(La hoja de **Contabilidad** ya está construida: ver §9.)

## 8. Nota

El one-liner de `docs/GUIA_OPERACION.md` §2.3 para aplicar DDL está
**desactualizado**: `DBLoader.get_connection()` es un *context manager*, así que
`DBLoader().get_connection().cursor()` falla con
`'_GeneratorContextManager' object has no attribute 'cursor'`. Hay que usar
`with`:

```python
python -c "import sys; sys.path.insert(0,'.'); from classes.db_loader import DBLoader; \
sql=open('sql/marts/23_mv_dashboards.sql',encoding='utf-8').read(); \
c=DBLoader().get_connection(); \
conn=c.__enter__(); cur=conn.cursor(); cur.execute(sql); conn.commit(); c.__exit__(None,None,None); \
print('aplicado')"
```

---

## 9. Fase 2 — hoja de CONTABILIDAD

DDL en `sql/marts/26_contabilidad_dashboards.sql`; permisos en `24_rol_intranet.sql`
(que hay que **re-ejecutar después** del 26, aunque numéricamente vaya antes).

Sustituye la hoja «Informe Contabilidad» del PBIX, que son **seis** sub-páginas:
PYG · Situación Financiera · Flujo de Efectivo · Comportamientos · Detalle · KPIs.

### 9.1 Lo que se midió antes de escribir el DDL

| Dato | Valor |
|---|---|
| Rango contable | 2023-12-31 → 2026-08-09 (**33 meses**) |
| Líneas del hecho | 4.375.278 |
| `SUM(debito) - SUM(credito)` | **−0,01** ⇒ partida doble cuadrada y **historia completa** |
| Asiento de apertura | 2023-12-31, 681 líneas (empresa 1). La empresa 8 arranca 2025-12-01 |
| Cuentas clases 1/2/3 · 4/5/6/7 · 8/9 | 960 · 938 · 48 (**las de orden, sin un solo movimiento**) |
| Cuentas sin `codigo` en clases 1-7 | **0** ⇒ no hay fallback a `nivel_movimiento` |
| Terceros con movimiento contable | 137.612 |
| Centros de costo con movimiento | 62 de 67 |
| Cuentas usadas por 1 sola empresa / por las 2 | **923 / 1** |

El cuadre de −0,01 es lo que hace legítimo calcular `saldo_acum`: sin el asiento de
apertura, todos los saldos estarían desplazados por una constante y el balance
**seguiría cuadrando** —el error sería simétrico e invisible—.

### 9.2 Objetos expuestos

| Objeto | Grano | Filas | Para qué |
|---|---|---|---|
| `v_dim_cuenta_bi` | cuenta (1.945) | — | las 14 columnas que en Power BI son DAX |
| `mv_contab_cuenta_mes` | empresa × mes × cuenta | 9.366 | **base**: la única que escanea el hecho |
| `mv_balance_mes` | empresa × mes × cuenta, clases 1/2/3, **densa** | 14.949 | situación financiera (4 niveles) |
| `mv_pyg_mes` | empresa × mes × concepto × **cuenta_codigo (N4)** | 972 | estado de resultados y KPIs |
| `mv_flujo_mes` | empresa × mes × renglón de flujo | 351 | flujo de efectivo (solo lo agregable) |
| `mv_contab_tercero_mes` | empresa × mes × tercero, **pivotada** | 250.526 | comportamientos y detalle |
| `mv_contab_centro_mes` | empresa × mes × centro (+ `plan`) | 564 | comportamiento por centro |
| `mv_contab_canal_mes` | empresa × mes × categoría × canal | 611 | comportamiento por canal |
| `bi_pyg_renglon` | renglón | 17 | catálogo y **orden decimal** de los renglones derivados |
| `bi_tasa_renta` | empresa | 2 | 39 % HFA / 35 % PCN |
| `v_lk_cuenta` | cuenta | — | lookup del PUC con la clasificación derivada |

Aplicar el DDL entero tarda **12,7 s**. El hecho contable y `dim_cuenta` **siguen
negados** al rol: verificado con `has_table_privilege`.

### 9.3 Las reglas exactas (verificadas al peso contra el informe)

PCN (empresa 8), mayo-2026 — lo que devuelve `mv_pyg_mes` coincide **exactamente**:
ingresos operacionales `6.830.236.960` · costo de ventas `2.801.095.140` · gastos
admin `404.721.946` · gastos de ventas `2.651.211.097` · D&A línea `3.132.892` · D&A
total `6.469.192` · ingresos no op. `84.808.759` · gastos no op. `80.724.548`.
Derivados: UB `4.029.141.820` · UO `970.075.885` · EBITDA `976.545.077` · UAI
`974.160.096` · provisión al 35 % `340.956.034` (diferencias de 1 peso por redondeo).

⚠ **Las dos reglas de gasto NO son simétricas** — es el error más fácil de cometer:

| Medida | Definición |
|---|---|
| gastos de administración | grupo **51 EXCLUYENDO** `cuenta_codigo` 5160/5165 |
| gastos de ventas | grupo **52 COMPLETO** (sí incluye 5260/5265) |
| D&A (renglón del informe) | 5160, 5165 |
| D&A total (addback del EBITDA) | 5160, 5165, **5260, 5265** |

Por eso `mv_pyg_mes` lleva el **N4 en el grano**: agregando solo por grupo, 5160/5165
caen dentro del 51 y EBITDA, utilidad operativa y la línea de D&A dejan de ser
calculables — y no se puede recuperar después.

Signo de presentación: `clase_codigo IN ('4','2','3') → −1`. Así ingresos y gastos
salen ambos positivos y utilidad bruta = ingresos − costo.

**Base de fecha**: los estados financieros van por **fecha contable** (`fecha_key`),
no por `fecha_factura` ni `fecha_venta`. Consecuencia: «ingresos por cliente» de esta
hoja **NO cuadra** con `venta` del tablero de Ventas — aquí no se excluyen reversos ni
notas débito, porque contablemente son movimientos reales.

### 9.4 Empresa única y obligatoria

Los estados financieros **nunca se consolidan**. Cinco motivos acumulativos:

1. PUC distinto: 923 cuentas las usa una sola empresa, solo 1 las dos.
2. HFA no tiene grupo 51 — todo su gasto operativo va al 52. Consolidado, la fila
   «gastos de administración» sería la de PCN sola.
3. `seccion`/`concepto`/`nivel_movimiento` (de los reportes Odoo) solo están poblados
   para la empresa 8.
4. **Intercompañía**: en el informe, el 4.º proveedor de PCN es la propia empresa 1
   con 714 mill. Un consolidado lo duplicaría y nada aquí puede detectarlo.
5. Las tasas de renta difieren (39 % / 35 %).

`empresa_id` es la primera columna de todos los índices y la intranet rechaza una
consulta sin empresa.

⚠ **Enero-2026 no es un hueco de datos**: ese mes se facturó en la **empresa 1**
(clase 4 = 7.535.406.985) y PCN solo tuvo 33.898.521; desde febrero manda PCN. Con el
filtro de empresa única, enero se ve casi vacío para PCN y hay que explicarlo en la UI.

### 9.5 Tres cálculos del informe que están MAL y aquí se corrigen

Decisión de William (2026-07-29): corregir, aunque esas páginas dejen de cuadrar con
Power BI.

1. **Situación Financiera** mostraba el **movimiento del mes**, no el saldo, y
   arrastraba dentro las cuentas de resultado: la fila en blanco de encima de ACTIVO
   (−974.160.096,79 en mayo) es *idéntica* a `UTILIDAD ANTES DE IMPUESTOS` del PYG, y
   por eso la fila `Total` daba 0,00 — era la partida doble completa (clases 1-7), no
   un cuadre de balance. Correcto: `saldo_presentacion` (acumulado, con signo),
   filtrado a clases 1/2/3, y el resultado del ejercicio como renglón de patrimonio.
   **Verificado**: `ACTIVO 27.145.470.011 = PASIVO 13.469.553.885 + PATRIMONIO
   4.938.368.827 + resultado 8.737.547.300`, diferencia **−1 peso**.
2. **Flujo de Efectivo** estaba roto: «ACTIVIDADES DE FINANCIACIÓN» traía
   85.188.799,95, *exactamente* el mismo valor que «ACTIVIDADES DE INVERSIÓN», cuando
   las obligaciones financieras del mes eran −1.702.189.935,80. Y la columna `Total` de
   «FLUJO DE CAJA INICIAL» era el valor de un mes, no una suma. `mv_flujo_mes` expone
   solo los renglones **agregables** con el signo ya resuelto (un aumento de activo
   consume caja); los derivados y los de stock los arma la intranet.
3. **KPIs** daba DIO y DSO en **días negativos**, por dividir por un Δ en vez de por
   el saldo acumulado. Con `mv_balance_mes.saldo_acum` sale bien.

### 9.6 Refresco

`refrescar_mv_dashboards.py` separa `MVS_VENTAS` (cada tick) de `MVS_CONTAB` (**solo
el tick `:00`**, cuando `run_dw` corre en modo completo). Las contables son de grano
mensual y salen de asientos, no de facturas al minuto: 15 minutos de frescura no
aportan nada, y en los ticks ligeros las líneas nuevas llegan aún **sin `categoria`**,
así que el panel de canales mostraría un bucket `(sin categoria)` que se vacía al
cierre de cada hora.

**Duraciones medidas** (2026-07-29, refresco `CONCURRENTLY` de las siete):
`mv_contab_cuenta_mes` 4,1 s · `mv_contab_tercero_mes` 6,7 s · `mv_contab_centro_mes` 2,5 s ·
`mv_contab_canal_mes` 1,4 s · `mv_balance_mes` 0,5 s · `mv_pyg_mes` 0,2 s · `mv_flujo_mes` 0,2 s
→ **15,6 s en total**. Sumado a los ~53 s de las de ventas, el tick `:00` sigue con margen de sobra
(una corrida completa del ETL tarda ~26 s en Railway).

⚠ **El orden de `MVS_CONTAB` no es negociable**: `mv_contab_cuenta_mes` va primera y
las tres siguientes derivan de ella. Al revés servirían los datos del refresco
anterior con un `refreshed_at` nuevo — la intranet invalidaría su caché y mostraría
datos viejos como frescos, sin que nada lo delate.

### 9.7 Lo que queda fuera del v1, y por qué

- **Desperdicio de materia prima** (KPI del informe): **no es derivable** del DW. El
  hecho es contable puro y no se extraen `stock.move` ni datos de manufactura. En
  Power BI da 0,00 en los 6 meses, o sea que allí también está vacío.
- **Intensidad de anticipos a proveedores** y **anticipos de clientes / ventas**:
  faltan los códigos PUC exactos. También dan 0,00 hoy. Cuando el contador los
  indique, salen de `mv_balance_mes` sin MV nueva.
- **Consolidado entre empresas**: requiere eliminación de intercompañía explícita.

## 10. Fase 3 — hoja de VENTAS completa (2026-07-30)

DDL: `sql/marts/27_ventas_dashboards_fase2.sql`. GRANTs y los dos lookups
ampliados: `sql/marts/24_rol_intranet.sql` (**re-ejecutarlo después del 27**).

La fase 1 (§2) cubrió solo el **Resumen**. Esta fase añade las 9 sub-páginas
restantes del informe de Power BI más una nueva que allí no existe.

### 10.1 Qué faltaba y de dónde sale

| Hoja del informe | Lo que faltaba | Dónde está ahora |
|---|---|---|
| Facturación (diario) | nada | `mv_ventas_dia` (ya existía) |
| Clientes | nada | `mv_ventas_mes` + `mv_ventas_kpi_mes` + `v_lk_producto` |
| Canal | nada | `mv_ventas_mes` por `categoria` |
| **Página web** | nada — es el Resumen filtrado | `categoria = 'SHOPIFY'` |
| **Mayoristas** | la **zona** | `v_lk_tercero.zona` (nueva) |
| **Línea y categoría** | **línea** y **categoría comercial** | `v_lk_producto.linea` / `.linea_categoria` (nuevas) |
| **Kits** | unidades a nivel de kit | `mv_ventas_kit_mes` (nueva) |
| **Productos** | fecha de lanzamiento y ciclo de vida | `bi_producto_lanzamiento` + `bi_ciclo_vida` (semillas) |
| Nuevos vs recurrentes | primera compra por cliente | `mv_ventas_cliente_primera` (nueva) |
| Tasa de recompra | conteo de clientes con ≥2 facturas | `mv_ventas_recompra` (nueva) |

### 10.2 Mediciones (2026-07-29/30, solo lectura)

```
SHOPIFY 2026 ................ 6.774.546.547 = 12,53 %   ← «Pagina Web» del informe: $6,75 mil M ✔
presupuesto por zona jun-26 .. 2.400.000.001            ← total del informe, exacto ✔
  ANTIOQUIA 756.089.709 · OCCIDENTE 730.133.981 · CENTRO 471.282.251 · COSTA Y ORIENTE 442.494.060
zona: cobertura del canal .... 100 % de MAYORISTA NV (las 4 zonas suman su total)
bi_lineas por CÓDIGO ......... 35/35 filas, 94,43 % del valor 2026
bi_lineas por NOMBRE ......... 16/35 filas, 39,90 %      ← el error fácil
kits 2024/2025/2026 .......... 26.474 / 47.407 / 32.851 unidades de kit
  las mismas desde la explotada .. 139.370 en 2026       ← INFLADO ×4,2
recompra 2026 total / SHOPIFY . 14,07 % / 12,87 %        ← informe: 13,14 % en Shopify
primera venta por producto ..... 2024-06 → 2026-06 (38 productos)
```

Cifras de **2025 (año cerrado)**, estables para fijar en tests:

```
venta 2025 ......... 82.417.391.917      unidades 2025 .... 4.044.256
por línea .......... TRADICIONAL 31.410.435.978 · TONGOLÉ 23.447.325.187 ·
                     POCION PLUS 10.686.380.776 · DUTONIC 5.698.663.004 · B8 3.108.030.225
kits 2025 .......... 47.407 unidades · 6.269.015.175 (idéntico por las dos vías)
```

⚠ **No fijar cifras de 2026 en un test**: el ETL corre cada 15 minutos y el año en
curso se mueve. Entre dos mediciones del mismo día MAYORISTA NV pasó de
18.126.483.426 a 18.135.911.362 y los kits de 32.851 a 32.904. Para tests, usar
2025 o invariantes estructurales («las 4 zonas suman el total del canal»).

### 10.3 Reglas exactas (las que es fácil equivocar)

- **`bi_lineas` se une por el CÓDIGO de los corchetes**, no por el nombre:
  `upper(btrim(substring(bl.producto FROM '\[(.*?)\]'))) = upper(btrim(p.codigo))`.
  El nombre del Excel no coincide letra a letra con `dim_producto.nombre`.
- **Los 5 productos sin línea son reales, no un fallo del join**: PCN32, PCN33,
  PCN34, PCN35 y PCN36 (CONTROL CASPA y ANTICAÍDA), $3.009 M = 5,57 % de 2026.
  **Faltan en `LINEAS Y CATEGORIAS.xlsx`** — al añadirlos, la cobertura sube sola.
- **Las unidades de kit se leen de `v_ventas_producto`**, no de `v_ventas_bi` /
  `v_ventas_explotada`: ahí un kit aparece una vez por componente con la *misma*
  `cantidad_neta`, así que sumarla infla ×4,2. El **valor** sí coincide por las dos
  vías (la explosión prorratea): verificado, 6.269.015.175 en 2025.
- **`mv_ventas_recompra` tiene columna `nivel` y sus niveles NO se suman.** Un
  `COUNT(DISTINCT factura_id)` por cliente no se rueda hacia arriba: quien compró el
  producto A una vez y el B una vez tiene «1 vez» en cada producto y «2 veces» en el
  total. Medido en 2026: los niveles `canal` suman 43.741 clientes y el nivel `total`
  da 43.557. Siempre `WHERE nivel = '…'`.
- **`mv_ventas_recompra` no lleva empresa a propósito**: un cliente que recompra lo
  hace sin importar qué sociedad facturó. Partirlo por empresa contaría dos veces al
  que compró en las dos.
- **`v_lk_tercero.zona` es la zonificación del canal mayorista** aplicada al
  departamento. Queda poblada para casi cualquier cliente colombiano (~97,8 %), así
  que sirve como corte geográfico en otros canales — pero es la regional del
  mayorista, no una propia de cada canal. `'sin zona'` (literal) = departamento
  extranjero mapeado; `NULL` = sin departamento.

### 10.4 Lo que NO cuadra con Power BI, y por qué está bien

- **Kits: −6,3 %** (106.732 unidades históricas contra 113.862). `v_ventas_producto`
  excluye `es_reverso`, las anulaciones reales. Por kit la diferencia es del 0,1 %
  (PCNKIT12: 15.137 vs 15.113). Mismo criterio ya fijado para el Resumen.
- **Recompra en Shopify: 12,87 % contra 13,14 %.** El informe va por fecha de
  factura e incluye reversos.
- **Penetración de portafolio**: en Power BI da 103 %, o sea que su denominador está
  fijo. Aquí se define como productos vendidos / portafolio comercial activo (46
  productos no-kit con código PCN/KD/TNG/B8) y por tanto no puede pasar de 100 %.

### 10.5 Datos que dependen del negocio

- **`bi_producto_lanzamiento`** viene sembrada con las **17 fechas legibles** en la
  captura del informe. Faltan los demás productos y los 39 kits. Sin fila, la
  intranet muestra «sin fecha de lanzamiento» en lugar de un ciclo de vida
  inventado. **No derivar la fecha con `MIN(fecha_venta)`**: la historia arranca en
  2024-06 y a [PCN07] (lanzado 2021-09) lo movería de «Clásico» a «Maduro»,
  cambiando su meta del 2 % al 5 % sin que nada lo delate.
- **`bi_ciclo_vida`**: las metas (20 / 5 / 2 %) se leen literalmente del informe,
  pero **los cortes en meses (18 y 36) son una inferencia** de los casos visibles
  (antigüedad 12 → Crecimiento, 25 → Maduro, 37+ → Clásico). Están en tabla para
  que el negocio los corrija sin desplegar.

### 10.6 Fuera de alcance de esta fase

- **Margen bruto** y **penetración/cobertura** son de **otro** `.pbix` (su menú es
  Ventas / Margen / Cartera). El margen necesita costo por producto, que el DW **no
  tiene**: `dim_producto` no trae `standard_price`. Solo hay margen por la vía
  contable (`mv_contab_canal_mes`, ingresos grupo 41 − costos grupo 61).
- **Cartera** sigue pendiente como hoja propia (§7).
- **Clientes Elite** y **Mayoristas2**: no hay captura de referencia.

### 10.7 ⚠⚠ La venta de SHOPIFY del DW **no es comparable** con el `Total` de Shopify

Medido el **2026-09-07** cruzando el export de pedidos de Shopify contra el DW (agosto de 2026).
Auditor reusable: **`python conciliar_shopify.py --csv <orders_export.csv>`** (solo lectura).

**La llave existe y funciona:** `Name` de Shopify (`#157126`) ↔ **`account.move.ref`** de Odoo, que
en el DW es `fact_movimiento_contable.referencia`. Casan **5.385 de 5.424** pedidos.

#### ⭐⭐ El flete que paga el cliente NO SE FACTURA — la prueba está en la CxC

La primera versión de esta sección decía que el flete «simplemente no es venta de cosméticos y no es
error de nadie». **Se quedó corta.** La prueba decisiva no es el importe de la venta sino la
**cuenta por cobrar**: la CxC de los documentos de Shopify de agosto suma **972.082.539**, que es
**exactamente `base + IVA`**, mientras el cliente le pagó a Shopify **1.017.897.929**. En el CSV que
produce el auditor, `cxc_odoo = con_iva_odoo` en **todas** las filas.

⇒ **Los 34.152.000 de flete que el cliente pagó no están en ninguna factura** — ni como venta ni en
otra cuenta. En Odoo todo Shopify aterriza en **una sola cuenta clase 4** (`41353801 VENTA DE
COSMETICOS GRAVADO 19%`, 12.132 líneas en agosto) y **no existe cuenta ni producto de transporte**.

⚠ **Esto NO es un fallo del DW: el DW refleja Odoo con exactitud.** Es una **pregunta contable
abierta** — si el cliente paga el flete, ¿debe ir en la factura? Este repo la plantea con números y
**no la responde**; no se debe cerrar desde aquí.

#### Las TRES cifras que todo el mundo llama «la venta de Shopify»

| cifra | qué es exactamente | agosto 2026 |
|---|---|---:|
| Shopify `Total` | lo que el cliente **pagó** (lleva flete) | 1.017.897.929 |
| **CxC de Odoo con IVA** | lo que se le **facturó** al cliente | **972.082.539** |
| base clase 4 | ingreso facturado, sin IVA | 816.876.092 |
| **`mv_ventas_mes`** con IVA | venta de **producto comercial** ← lo que ve la intranet | **953.387.670** |
| `mv_ventas_mes` sin IVA | ídem | 801.166.118 |

**Las tres son correctas y miden cosas distintas.** Comparar dos cualesquiera de frente produce un
«hueco» que no existe — y es exactamente lo que pasa cuando administración dice «975» y el tablero
dice «953».

El puente de agosto de 2026, concepto por concepto:

```
Shopify `Total` (5.424 pedidos) ..............  1.017.897.929
(−) 34 pedidos `expired` (no pagados) ........     −7.500.470   correcto: Odoo no factura lo no pagado
(−)  5 pedidos `paid` facturados en SEPT .....       −824.200   correcto: borde de mes (ver abajo)
(−) FLETE cobrado (2.846 pedidos) ............    −34.152.000   correcto: Odoo no factura el flete
= producto de los 5.385 comunes ..............    975.421.259
  Odoo con IVA de esos mismos pedidos ........    975.421.259   ✔ AL PESO
(+)  3 facturas de pedidos de julio ..........       +798.200   borde de mes
(−) 13 notas credito (retractos) .............     −4.136.920   devoluciones reales
= Odoo/DW agosto con IVA .....................    972.082.539   ✔ AL PESO (base 816.876.092 × 1,19)
```

**La prueba fuerte:** de los 5.385 pedidos comunes, **cada uno** cumple `dif = 0` **o**
`dif = flete`; el residuo «otra cosa» es **0 pedidos**. El flete explica el **74,5 %** de la
diferencia del mes. Shopify facturó 57.096.000 de flete y **regaló 22.944.000** en 1.912 pedidos
(envío gratis: `Shipping` 12.000 anulado por `Discount Amount` 12.000) — de ahí que 2.539 pedidos
cuadren exactos sin restar nada.

⚠ **`Taxes` del CSV NO es el IVA del 19 %** (7.168,91 en un pedido de 214.500). No sirve para el
cruce. El IVA se lee del **asiento** (base clase 4 + cuenta **2408**), como en §«tres lecturas del
dinero». Y **el factor no se cablea**: en Shopify sale **1,19000 exacto** (a consumidor final todo
es gravado), pero se mide — en cuanto entre un producto excluido, un 1,19 fijo mentiría.

⚠ **El borde de mes es ASIMÉTRICO por construcción:** el CSV se filtra por `Created at` y el DW por
`fecha_factura`. Un pedido de julio facturado en agosto está en el DW y no en el CSV (los 3
`out_invoice`, con `#` bajo: `#157048/70/78`); uno de agosto facturado en septiembre, al revés.

⚠ **Las notas crédito no traen `#` de Shopify:** su `ref` es `'Reversión de: FE51933, CLIENTE SE
RETRACTA DE LA COMPRA'`. Por eso quedan como «solo en Odoo» y hay que sumarlas al puente a mano;
no son un descuadre.

⭐ **CERO HUECOS REALES.** Los 5 pedidos pagados que aparecían sin factura en agosto (`#161669`,
`#161951`, `#162069`, `#162449`, `#162548` = 824.200) son todos del **28–31 de agosto** y **se
facturaron el 1–2 de septiembre**: `FE55848`, `FE55851`, `FE55852`, `FE55796`, `FE55502`, y sus
bases × 1,19 dan **exactamente** el `Total` de Shopify de cada uno. Eran **borde de mes**, no un
hueco. ⇒ **Todos los pesos de agosto están explicados y no hay nada que arreglar en el DW.**

⚠ Por eso el auditor **no llama «hueco» a ese bloque**: lo resuelve buscando esas referencias en el
hecho **sin filtro de fecha** y las clasifica `FACTURADO_OTRO_MES` con su número de factura.
Llamarlo hueco habría mandado a contabilidad a buscar 824.200 que estaban perfectamente facturados.

#### El CSV factura a factura

`python conciliar_shopify.py --csv <export.csv> --salida detalle.csv --salida-kits kits.csv`

Una fila por pedido/documento con **`situacion`**, el **número de factura** (`fact.numero`) y
`cxc_odoo`. Separador `;` y UTF-8 con BOM para que Excel es-CO lo abra bien. Agosto de 2026:

| `situacion` | pedidos | Shopify pagó | Odoo facturó |
|---|---:|---:|---:|
| `CUADRA` | 2.539 | 517.575.090 | 517.575.090 |
| `FLETE_NO_FACTURADO` | 2.846 | 491.998.169 | 457.846.169 |
| `NO_PAGADO` (expirados) | 34 | 7.500.470 | 0 |
| `FACTURADO_OTRO_MES` | 5 | 824.200 | 0 |
| `FACTURA_DE_OTRO_MES` | 3 | 0 | 798.200 |
| `NOTA_CREDITO` | 13 | 0 | −4.136.920 |
| **TOTAL** | **5.440** | **1.017.897.929** | **972.082.539** |

⚠ **`REVISAR` debe salir en 0 pedidos.** Es la clase residual: si aparece algo ahí, es un caso que
ni cuadra ni se explica por el flete, o sea el problema nuevo.

#### ⚠⚠ 9 KITS **ARCHIVADOS** SIN `default_code`: venta real que ningún tablero cuenta

**9 kits** (`es_kit = true`) **están ARCHIVADOS en Odoo y sin `default_code`**, y
`v_ventas_producto` exige prefijo `PCN%/KD%/TNG%/B8%` ⇒ quedan fuera de `v_ventas_bi` y de **todas**
las MV de ventas. Medido el 2026-09-08: **16.201.235 sin IVA en Shopify-agosto** y **390.085.902 en
2026**, de los cuales **388.879.196 = 99,7 % es SHOPIFY** (el resto, call center).

⭐ **No son registros muertos: venden todos los meses de 2026** sin interrupción (37,6 M en enero,
162,5 M en abril, 16,2 M en agosto) ⇒ **Shopify está facturando contra productos que Odoo tiene
dados de baja**. Es un problema de datos en Odoo / la integración de Shopify, no del DW.

Los 9: KIT CONTROL GRASA Y CRECIMIENTO · KIT RIZOS LARGO Y ABUNDANTES · KIT MASCARILL SOS + BOOSTER
· KIT ANTI-FRIZZ RIZOS · Kit Doble Poder Reparador · KIT PROTECCIÓN DE VERANO · KIT PRE DECOLORACIÓN
· KIT DE REPARACIÓN CON DOYPACK · KIT LOVE REFILL (este sin venta en 2026). Lista por mes × canal
con `conciliar_shopify.py --salida-kits`.

⚠⚠ **POR ESO CONTAR KITS EN LA UI DE ODOO DA 32 Y AQUÍ 41.** La categoría
`Inventario/Producto Terminado/Kits` (id **205**) tiene **32 activos —todos con código— + 9
archivados —todos sin código— = 41**. La UI de Odoo **oculta los archivados** por defecto; el ETL
los trae a propósito (`CTX_ALL = {"active_test": False}`) para que un hecho histórico conserve su
fila de dimensión. **Ni es el Excel ni es multiempresa**: `es_kit` sale de `mrp.bom` phantom de Odoo
(70 BOMs / 39 templates) y el Excel de kits de Drive carga `raw.dim_kits` desde una función
**huérfana** de `classes/drive_loader.py` que ningún objeto de `marts` lee. Los 41 tienen
`company_id` vacío.

⚠ Y **ninguno de los 9 tiene un kit activo con el mismo nombre** ⇒ **no son duplicados** de los 32
(que venden 4.443 M en 2026). La sospecha de duplicado aplica solo a `PCNKIT16`/`PCNKIT39`.

⛔ **NUNCA filtrar por `active` para «limpiar» esto** (decisión de William, 2026-09-08): la venta
histórica de un producto archivado tiene que seguir apareciendo. Si se filtrara, **un informe de un
mes cerrado cambiaría de cifra solo con el tiempo**, cada vez que alguien archive un producto.

⚠ **La corrección tampoco es quitar el filtro de producto comercial.** En el mismo saco caen
`Descuento financiero en ventas` (−2.854 M en 2026), ASESORÍA EN MERCADEO, COMISIONES,
ARRENDAMIENTO, ALOJAMIENTO e INTERESES DE PRÉSTAMO, que **no son venta de producto**. La salida
buena es la definición de §10.8.

### 10.8 Qué define un «PRODUCTO COMERCIAL» (y qué se queda fuera por eso)

Auditor: **`python diagnosticar_producto_comercial.py`** (solo lectura; `--mes`, `--categoria`,
`--salida`). Medido el 2026-09-08.

**La definición vigente es UNA condición**, en `sql/marts/14_ventas.sql:213` (y repetida en `:259`
para `v_nc_sin_asignar`):

```sql
AND p.codigo IS NOT NULL
AND (p.codigo LIKE 'PCN%' OR p.codigo LIKE 'KD%' OR p.codigo LIKE 'TNG%' OR p.codigo LIKE 'B8%')
```

⇒ Es el **prefijo del `default_code` de Odoo**: una **convención de nombres**, no un campo del
negocio ni una marca que alguien mantenga. De ahí sus **tres modos de fallo**, medidos en 2026
(clase 4, `es_venta`, sin reversos):

| modo de fallo | efecto | 2026 |
|---|---|---:|
| producto **sin `default_code`** | invisible | **9 kits archivados = 390.085.902** |
| código con **otro prefijo** | invisible | sachets `SCHT0x` 13,4 M · `MAE26` neceser 3,0 M · `ADD25/23/11` merch |
| prefijo correcto pero **no es producto terminado** | entra sin deber | `PCNKIT16` 7,7 M · `PCNKIT39` 0,9 M |

⭐ **UN PRODUCTO NUEVO ENTRA SOLO — no hay que hacer nada.** Comprobado con **PCN34** (MASCARILLA
FORTALECEDORA ANTICAIDA) y **PCN35** (ACONDICIONADOR CRECIMIENTO Y CAIDA): código limpio de 5
caracteres, primera venta el **2026-06-03**, y presentes en `mv_ventas_mes` de agosto **en 9 canales
cada uno** (≈472 M y ≈420 M). La duda «el tablero no cuenta los lanzamientos» es **infundada**; lo
que se pierde es lo que **no tiene código** o lleva **otro prefijo**. (El lanzamiento que aún no
vende es **PCN37 SERUM DE PUNTAS**: en `dim_producto`, sin `codigo_barras` y con 0 líneas.)

#### La alternativa que Odoo ya mantiene: el árbol de categorías

`dim_producto.categoria` vale `Inventario/Producto Terminado/<Línea>` para un producto real. Las dos
definiciones cruzadas sobre 2026:

| pasa prefijo | es `Producto Terminado` | productos | líneas | base |
|---|---|---:|---:|---:|
| ✔ | ✔ | 68 | 193.421 | 65.484.906.812 ← el núcleo, coinciden |
| ✘ | ✔ | 18 | 2.801 | **+445.404.849 ← lo que el tablero PIERDE** |
| ✔ | ✘ | 2 | 56 | 8.617.160 ← se perdería al cambiar |
| ✘ | ✘ | 31 | 1.054 | **−1.256.183.698** ← descuentos y servicios, bien fuera de ambas |

La categoría es un **ancla mejor**: alguien la mantiene, recoge los kits sin código y **excluye sola**
los descuentos y servicios. Precedente: la **línea de producto** ya se migró de `bi_lineas` al árbol
de Odoo el 2026-07-30 por este mismo argumento (§10.5).

⚠ **Pero el cambio NO está decidido, y no es gratis:**
- De los 445,4 M, **390,1 M son los 9 kits archivados** (lo que claramente falta) y **55,3 M son merchandising
  y sachets de muestra** marcados `(OBS)` — TOTE BAG, VASO KIDS, RIÑONERA, NECESER, COSMETIQUERA
  NOVAVENTA. Son producto terminado vendido, pero **si cuentan como «venta de producto» es decisión
  de negocio**.
- Se perderían `PCNKIT16` y `PCNKIT39`, que tienen **`categoria = 'All'`** (sin categoría asignada
  en Odoo).
- ⚠⚠ **Y NO son «duplicados descartables»** (así se escribió el 2026-09-07 y **era incorrecto**):
  medido el 2026-09-08, `PCNKIT16` vende **7.715.899** y `PCNKIT39` **901.261** en 2026, los dos
  **solo por Shopify** y **en paralelo** a su gemelo archivado (que vende 131.141.970). O sea que
  hay **dos fichas del mismo kit recibiendo ventas del mismo canal**, y las dos son venta real.
  Por la regla del negocio («si se está vendiendo, se debe mostrar») **no pueden salir del tablero**:
  la salida es darles **categoría `PT/Kits` + `Disponible en PdV` en Odoo**, no una excepción en el
  SQL. Redacción anterior, que se conserva por trazabilidad: `PCNKIT16 Kit Control
  grasa y crecimiento` (categoría `All`, `es_kit = false`, 7,7 M) contra `KIT CONTROL GRASA Y
  CRECIMIENTO` (categoría `.../Kits`, `es_kit = true`, 131,1 M). Si lo son, **la raíz está en Odoo,
  no en el filtro del DW**. El auditor lo reporta como *sospecha*, no como hecho.

#### El puente «facturado → tablero» cierra

Bloque 4 del auditor. Shopify-agosto, comparando **por `fecha_factura` en los dos lados**:

```
COMERCIAL (entra al tablero) ..  801.017.715   =  mv_ventas_mes  801.017.715   ✔ residuo 0
KIT sin default_code .........   16.201.235   ← el único hueco
es_reverso (anuladas) ........     −342.857   correctamente excluidas
TOTAL facturado (clase 4) ....  816.876.092
```

⚠ **Comparar contra `periodo_aaaamm` (fecha de venta) en vez de `periodo_factura_aaaamm` inventa un
residuo de 148.403** en ese mes: es el desplazamiento de las NC al mes de su factura, no un
descuadre. Todos los canales juntos: residuo **+808.578 sobre 9.713 M = +0,008 %**, por lo mismo.

### 10.9 ⭐ La definición NUEVA: Producto Terminado con línea + `Disponible en PdV`

> ⭐ **RUNBOOK Y HANDOFF: [`ajuste_producto_comercial.md`](ajuste_producto_comercial.md)** — la
> secuencia exacta para aplicar el ajuste (3 fichas en Odoo → SQL → recrear 6 MV → verificar), las
> tres cifras medidas de agosto (801,0 → 807,7 sin arreglar Odoo → **817,2 arreglado**) y **lo que la
> intranet y su Claude tienen que saber cuando las cifras suban**. Es el documento al que apuntar
> desde el otro repo.


**Decisión de William (2026-09-08), validada contra Odoo en vivo.** «Producto comercial» = **producto
terminado, dentro de una LÍNEA, y marcado como disponible en el punto de venta**. Los `Add On's` y
los `Sachet` son producto terminado pero **no** son comerciales.

El campo es **`available_in_pos`** y ya está en el DW como **`dim_producto.disponible_pos`**
(`sql/marts/36_producto_comercial.sql`, aplicado). ⚠⚠ **Está STORED solo en `product.template`**: en
`product.product` es un `related` con `store = False` (verificado con `fields_get`), así que leerlo
del producto repetiría el fallo de `valid_ean`. El ETL lo resuelve por `product_tmpl_id` con el
caché `plantillas_pos` (patrón de `ciudades_odoo`). Repoblar:
**`python etl_dw_marts.py --backfill-productos`** (⚠ `--dims` no sirve: va por `write_date`).

**El flag separa el árbol casi perfecto** — es lo que valida la idea:

| categoría bajo Producto Terminado | en PdV | fuera de PdV |
|---|---:|---:|
| las **11 líneas** (Reparación, Tongole, Pocion Plus, Anti Caída, Kids, Control Caspa, Especializada, B8, Sport, Facial) | **todas** | 0 |
| `Kits` | 39 | **2** ⚠ |
| `Add On's` | 0 | **5** (41.950.738) ✔ fuera, como pide el negocio |
| `Sachet` | 0 | **5** (13.368.209) ✔ fuera |

Efecto medido: **70 → 75 productos, +333.397.879 en 2026 (+0,51 %)**. Entran 7 de los 9 kits
archivados; salen `PCNKIT16`/`PCNKIT39`.

⛔ **EL FLAG SOLO NO SIRVE — la condición lleva SIEMPRE la categoría además del flag.** Medido:
`Descuento financiero en ventas` tiene `available_in_pos = true` y vale **−2.854.516.334** en 2026.
Definir «comercial» solo por el flag **hundiría las ventas**. En el catálogo hay 5 productos así
(`Discount`, `IMPUESTOS ASUMIDOS`, `(VTAS) IVA ASUMIDO`, un template sin nombre y ese).

⛔ **Y `active` NO entra nunca** (§10.7): los archivados siguen contando.

**Estado (2026-09-08): la columna está en el DW y poblada; `v_ventas_producto` sigue con el prefijo.**
El cambio de definición espera **dos cosas en Odoo**, las dos de negocio:
1. **`KIT MASCARILL SOS + BOOSTER`** (48.070.864 en 2026) está en `.../Kits` pero **sin marcar en
   PdV** ⇒ con la casilla entra solo y el salto pasa de +333,4 M a **+381,5 M**. (`KIT LOVE REFILL`
   tampoco está marcado, pero no vende en 2026.)
2. **`PCNKIT16`/`PCNKIT39`** (8.617.160): categoría `All` y sin PdV ⇒ **saldrían**, y **sí se
   venden** (medido 2026-09-08: solo por Shopify, en paralelo a su gemelo archivado). Por la regla
   «si se está vendiendo, se debe mostrar» hay que **darles categoría `PT/Kits` + PdV en Odoo antes
   de aplicar el cambio**, no rescatarlos con una excepción en el SQL.

⚠⚠ **Y no dar por hecho que el SKU de Shopify existe en Odoo.** Búsqueda exhaustiva del 2026-09-08
(`ilike` sobre `default_code` y `barcode`, en `product.template` **y** `product.product`, incluyendo
archivados): de los 7 SKU que Shopify manda para estos kits, **solo `PCNKIT16` y `PCNKIT39` existen**
—y en categoría `All`, o sea fuera de la lista de Kits— mientras **`PCNKIT17`, `PCNKIT23`,
`PCNKIT30`, `PCNKIT6` y `PCNKIT3` NO EXISTEN en Odoo**: viven solo en Shopify. Odoo tiene 32 códigos
`PCNKIT*` y su numeración **salta justo en los que Shopify usa**.
⭐ **La lección de fondo: el `default_code` no lo escribe la integración de Shopify**, así que el
reporte no puede depender de él — que es exactamente lo que arregla definir el producto comercial
por **categoría + PdV**. Las fichas archivadas que reciben las facturas no tienen **ningún**
identificador: `default_code` y `barcode` los dos en NULL, verificado ficha por ficha.

Cuando se aplique, el cambio va en `sql/marts/14_ventas.sql:213` **y `:259`** (que repite la
condición para `v_nc_sin_asignar`), y ⛔ **obliga a soltar 6 MV y 3 vistas** y re-aplicar
**14 → 15b → 21 → 23 → 27 → 24** (los `GRANT` se pierden) — medido ~85 s.

**Los 2 add-ons mal etiquetados existen y son exactamente 2** (`ADD12 SALON BEATY BAG`, `ADD01
CARTUCHERA KIDS (OBS)`, los dos con el flag en `true`). ⭐ **No tienen venta en 2026 y la condición de
categoría los excluye igual** ⇒ el error humano **no rompe la definición**. Aun así, la condición
lleva `NOT LIKE '…/Add On''s%'` y `NOT LIKE '…/Sachet%'` explícitos como cinturón y tirantes, porque
un error así **con venta** sí entraría.

### 10.10 DEVOLUCIONES — `mv_ventas_devoluciones_mes` (2026-09-08)

DDL: **`sql/marts/37_devoluciones_dashboards.sql`**. ⚠ **Re-ejecutar `24_rol_intranet.sql` después.**
Refresco: **`MVS_VENTAS`**, en cada tick (sale del hecho). Medido: **246 filas, 4,3 s de DDL y 5,3 s
de refresco**.

**Por qué se creó:** hasta el 2026-09-08 **ningún** objeto concedido a `intranet_ro` contenía
devoluciones — revisados los 44 `GRANT` del archivo 24, cero coincidencias de
`devol|nota_credito|refund`. La intranet solo hace `SELECT` sobre esa whitelist, así que ni ella ni
el MCP podían responder «cuántas devoluciones tuvo Shopify en agosto». **Faltaba la fuente, no el
prompt.**

**Qué es una devolución aquí:** una nota crédito de venta (`tipo_movimiento = 'out_refund'`),
contada por **su propia fecha** (`fecha_factura` de la NC).

**Grano:** `empresa_id × periodo_aaaamm × categoria`.
**Columnas:** `documentos` · `documentos_anulacion` · `documentos_parcial` · `unidades` · `base` ·
`iva` · `con_iva` · `facturas` · `facturado_con_iva`.

#### ⚠⚠ Las cuatro reglas de uso

1. ⛔ **`venta` YA ES NETA DE DEVOLUCIONES: nunca restar estas cifras de la venta.** Dos mecanismos:
   la **anulación total** (`es_reverso`) hace que `v_ventas_producto` excluya la factura **y** su NC
   —esa venta nunca existió—, y la **NC enlazada** por `map_nc_factura` resta dentro de `venta` en el
   mes de **su factura original** (`fecha_venta`). La MV es **informativa**, no un ajuste.
2. **El grano lleva empresa y hay que sumarla** para la vista del canal: Shopify factura por las dos
   (febrero de 2026 = 4.468 + 491 facturas). Sin sumar, el mes sale partido en dos filas.
3. ⛔ **La tasa NO es una columna, a propósito.** Se agrega primero y se divide después:
   `SUM(con_iva) / SUM(facturado_con_iva)`. Guardarla invitaría a promediar filas, y en la empresa
   pequeña salen tasas del 20 % sobre 4 facturas que se comerían la realidad.
4. ⚠ **`facturado_con_iva` puede ser 0** (meses con NC de facturas de otro mes y cero facturación
   propia) ⇒ la tasa **no es calculable**: pintar un guion, nunca un 0 %. Y **un mes en curso está
   incompleto**: fuera de máximos, mínimos y promedios.

⚠ Los importes se guardan **en positivo** (con `abs()`, porque `base`/`iva` vienen negativos del
hecho y `cantidad` positiva) a propósito: una columna negativa invita a sumarla a `venta` «para
restar», que es justo el doble conteo. La primera versión negaba las unidades y salían en negativo.
⚠ El IVA sale del **asiento** documento por documento, no de un factor cableado (1,19 en gravado,
1,00 en EXPORTACION).

#### Cuadre verificado — SHOPIFY 2026 (agregando empresas)

| mes | facturas | facturado c/IVA | devoluc. | anul. | parc. | und | devuelto c/IVA | tasa |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 202601 | 3.564 | 637.863.600 | 13 | 13 | 0 | 21 | 2.004.375 | 0,31 % |
| 202602 | 4.959 | 859.425.255 | 19 | 18 | 1 | 38 | 3.398.820 | 0,40 % |
| 202603 | 4.822 | 885.133.513 | 17 | 16 | 1 | 40 | 2.532.900 | 0,29 % |
| 202604 | 18.426 | 3.126.464.245 | 56 | 53 | 3 | 150 | 9.486.570 | 0,30 % |
| 202605 | 4.003 | 713.726.108 | 15 | 14 | 1 | 22 | 1.935.015 | 0,27 % |
| 202606 | 4.409 | 795.742.480 | 9 | 9 | 0 | 22 | 1.700.430 | 0,21 % |
| 202607 | 6.094 | 1.138.227.611 | 12 | 12 | 0 | 15 | 2.139.000 | 0,19 % |
| 202608 | 5.388 | 976.219.459 | 13 | 12 | 1 | 50 | 4.136.920 | 0,42 % |

⭐ **La tasa es notablemente estable: media 0,30 %, banda 0,19 %–0,42 %.** Máximo **abril**
(9.486.570 / 56 NC) y mínimo **junio** (1.700.430 / 9 NC); promedio 3.416.754/mes y 19,3 NC/mes.
⚠ **Abril no es un problema de calidad, es de volumen**: facturó 18.426 documentos contra los 4-6
mil habituales y su tasa fue exactamente la normal. El mes que se sale es **agosto: 0,42 %**, la
tasa más alta del año sobre volumen normal.
⚠ **En Shopify casi todas son ANULACIONES COMPLETAS del pedido** (12 de 13 en agosto), no
devoluciones parciales: el cliente se retracta y se reversa la factura entera. «Pedido anulado» y
«devolución parcial» no son lo mismo para operaciones.
⚠ **La NC no trae el `#` del pedido de Shopify** (su `ref` es `'Reversión de: FE51933, CLIENTE SE
RETRACTA DE LA COMPRA'`): se atribuye al canal y al cliente, **no al pedido**.

#### Lo que falta, y está en el otro repo

La **tool del MCP** y el panel viven en `proyecto pocion/intranet`. Deben leer **solo** esta MV, y su
descripción tiene que llevar los sinónimos (*devolución, retracto, nota crédito, NC, reversión,
anulación, refund*) y las cuatro reglas de arriba — sobre todo la primera, porque es la que evita
que el modelo reste las devoluciones de una venta que ya es neta.

## 11. Fase 4 — hoja de NIELSEN (2026-07-30)

DDL: `sql/marts/28_nielsen_dashboards.sql`. GRANTs: `sql/marts/24_rol_intranet.sql`
(**re-ejecutarlo después del 28**). Refresco: `MVS_NIELSEN`, solo en el tick `:00`
(el dato es **semanal**; refrescarlo cada 15 min no puede traer nada nuevo).

### 11.1 El dataset

**636.106 filas** · 164 semanas (**2023-07-09 → 2026-08-23**) · **3 markets del origen + 1
derivado** · 3 categorías · 13 presentaciones (una vacía).
*(Export del 2026-09-07. Antes: 837.500 filas con 4 markets del origen, y antes 573.013 — ver la
trampa 0, el conjunto de markets cambió dos veces, y la trampa 10, la ventana es móvil.)*

Totales por market: combinado **2.520.247.408.238** · derivado (supermercados)
**2.027.703.713.951** · farmacias **492.543.694.288** · e-commerce **132.300.816.488**.

Los tres casts son **perfectos**: 0 filas mal formadas de 573.013 en `vtas_valor`,
`vtas_unds` y `dist_num`. Y `periods` parsea al **100 %** con
`to_date(split_part(periods,'fin ',2),'DD/MM/YY')` — el formato es
«1 sem 26-26 fin 28/06/26» y se toma la fecha de cierre, ignorando el número de semana
del texto (la fecha es lo que permite ordenar y agrupar sin ambigüedad).

### 11.2 Cotejo contra el informe — cuadró al segundo decimal

Validación original (**export del 2026-07-30**, `TOTAL COLOMBIA FARMACIAS`, todo el histórico
de entonces: 164 semanas, 2023-05-14 → 2026-06-28). Es el registro de que el modelo es
correcto:

```
total ventas ......... 474.124.569.959     el informe dice «474 mil M»      ✔
total unidades ....... 18.586.406          «18,59 mill.»                    ✔
precio medio ......... 25.509,21           «$25.510,16»                     ✔
marcas / productos ... 207 / 2.589         idéntico                         ✔
presentaciones ....... 13                  idéntico (con el blanco)         ✔
categorías ........... SHAMPOO      280.703.031.368  59,20 %               ✔
                       TRATAMIENTOS 112.474.208.195  23,72 %               ✔
                       BALSAMOS      80.947.330.396  17,07 %               ✔
share histórico ...... ELVIVE 9,70 · OTRAS 7,10 · DOVE 5,81 · TIO NACHO 5,20  ✔
share de ELVIVE mes .. 10,10 / 10,23 / 10,23 / 10,25 / 9,94 / 9,15 / 8,97 /
                       9,13 / 9,75 / 8,60 / 9,68 / 10,17   columna por columna ✔
```

⚠⚠ **CORRECCIÓN (2026-08-04): estas cifras SÍ se mueven, y aquí se afirmaba lo contrario.**
Decía que al ser «todo el histórico» no las movía el ETL y que **se podían fijar en un test**.
Es falso, y por un motivo que no se había visto: **el export de Nielsen es una VENTANA MÓVIL**
(ver trampa 10). El export del 2026-08-04 da, sobre el mismo market y «todo el histórico»:

```
total ventas ......... 484.179.801.326     (era 474.124.569.959)
total unidades ....... 18.907.635          (era 18.586.406)
precio medio ......... 25.607,63           (era 25.509,21)
marcas / productos ... 207 / 2.590         (era 207 / 2.589)
presentaciones ....... 13                  igual
categorías ........... SHAMPOO      285.301.200.000 aprox  58,92 %
                       TRATAMIENTOS 115.975.100.000 aprox  23,95 %
                       BALSAMOS      82.903.540.000 aprox  17,12 %
ventana .............. 164 semanas, 2023-06-11 → 2026-07-26
```

Y en el export del **2026-08-06**, FARMACIAS **no se movió** (es el universo estable de la
serie, útil justo por eso):

```
total ventas ......... 484.179.801.326     idéntico al export del 4-ago
total unidades ....... 18.907.635          idéntico
precio medio ......... 25.607,63           idéntico
marcas / productos ... 207 / 2.590         idéntico
```

Un cambio en estos números **no es una regresión**: es el export nuevo. Lo que sí se puede
fijar en un test son los **invariantes**: que los markets **no se suman** (con la jerarquía
medida de la trampa 1), que hay **3 categorías**, y el orden del ranking. ⚠ **No** fijar «4
markets» ni «Supermercados sin valor»: el conjunto de markets cambió el 2026-08-06 y puede
volver a cambiar.

### 11.3 Las trampas del dataset

> 🔴 **ESTADO VIGENTE DESDE EL 2026-11-20 — Nielsen separó FARMACIAS de SUPERMERCADOS.**
> Lo que sigue en esta sección (combinado, derivado, jerarquía) describe exports anteriores y se
> conserva como historia. Hoy el export trae **3 categorías × 3 markets, uno por archivo**, sin
> ningún roll-up (562.218 filas · 164 semanas, 2023-09-10 → 2026-10-25):
>
> | market (nombre de Nielsen) | etiqueta | valor de la ventana | contra lo anterior (160 semanas comunes) |
> |---|---|---|---|
> | `SUPERMERCADOS COLOMBIA` | Supermercados | 1.319.166.563.337 | 🔴 **64,2 %** de `SUPERMERCADOS (derivado)` — **otro universo** |
> | `FARMACIAS Areas Colombia` | Farmacias | 512.424.762.407 | razón **1,0000** con `TOTAL COLOMBIA FARMACIAS` — el mismo, renombrado |
> | `TOTAL CO ECOMMERCE` | E-commerce | 136.804.993.808 | idéntico al peso |
>
> - 🔴 **Las cifras de «Supermercados» anteriores al 2026-11-20 NO son comparables con las de
>   ahora.** El universo que se publicaba (`NEW TOTAL COLOMBIA`, luego combinado − farmacias) era
>   un 56 % mayor que el que Nielsen entrega hoy como supermercados, y la razón entre los dos no es
>   constante (0,68 en 2023 → 0,61 en 2026; entre 0,55 y 0,76 por semana): no es un factor, es otro
>   canal dentro. **Qué llevaba dentro es una pregunta para Nielsen**; el export no lo dice. La
>   serie de hoy sí es coherente consigo misma: la recarga trae las 164 semanas en el universo nuevo.
>   Por lo mismo, **el share de cualquier marca en supermercados cambió de base**.
> - **No hay universo total medido**: `es_universo_total` es `FALSE` en los tres. El total se arma
>   eligiendo varios canales base (`es_canal_base`), y es una **suma de canales**, ya no una cifra
>   de Nielsen. ⚠ Supermercados + Farmacias de hoy **no** reproduce el combinado retirado.
> - Los markets retirados **siguen en `bi_nielsen_market`** con su motivo (`… (retirado)`,
>   `es_canal_base = FALSE`) y sin datos; la intranet los oculta sola por `con_datos`.
> - La maquinaria del derivado (`v_nielsen_item_derivado`, la rama `derivado` de
>   `mv_nielsen_semana`, `v_nielsen_derivado_negativo`) **queda dormida**: sin combinado devuelve
>   0 filas. `v_nielsen_derivado_negativo` vacía **ya no prueba nada**.
> - La **marca propia aparece por primera vez en supermercados**, solo en la última semana
>   (2026-10-25): 3 productos, 204.400 pesos. Hacia atrás, un 0 % ahí es «no nos medían».
> - `SUPERMERCADOS COLOMBIA` **no trae UPC** (centinela `'(sin upc)'`), y **sí** `dist_num`.
> - ⚠ **El nombre del archivo no dice lo que trae**: `Shampoo (14).xlsx` es TRATAMIENTOS y
>   `Tratamientos (11).xlsx` es SHAMPOO. El loader lee market y categoría de las columnas.
> - ⚠ **Pendiente en el repo `intranet`**: `check_marts` §7n tiene cableados los nombres viejos
>   (`TOTAL COLOMBIA FARMACIAS`, el derivado, el combinado) y exige un universo total; va a salir
>   en rojo hasta que se actualice. Los paneles no: se guían por `es_canal_base`/`con_datos`.
> - Respaldo de la tabla anterior (636.791 filas, con el combinado):
>   `respaldos/bi_nielsen_antes_2026-11-20.parquet` (local, sin versionar).

0. ⚠⚠ **EL CONJUNTO DE MARKETS NO ES ESTABLE: cambió DOS VECES en un mes.** El 2026-08-06 se
   retiró `Total Colombia Supermercados` y entró el combinado; el **2026-09-07 desapareció
   `NEW TOTAL COLOMBIA`** (la matriz pasó de 3 categorías × 4 markets = 12 archivos a 3 × 3 = 9).
   ⇒ **No fijar «4 markets» como invariante en ningún test**, y la semilla conserva las filas de los
   markets retirados con su motivo en vez de borrarlas.
   ⇒ Como `NEW TOTAL COLOMBIA` era el canal de **supermercados**, ahora se materializa
   **`SUPERMERCADOS (derivado)` = combinado − farmacias** en `mv_nielsen_semana`. ⚠ Es un dato
   **CALCULADO aquí, no medido por Nielsen**: la resta se validó contra el market real mientras los
   dos coexistían (al peso en 99,23 % de las celdas, 0,00043 % de diferencia agregada) y la
   contención se re-verificó sobre el export nuevo: de las **56.699** celdas de farmacias las
   56.699 tienen par en el combinado, con **0 negativos**. `items` va **NULL** (un `COUNT(DISTINCT)`
   no se puede restar). La red de seguridad es **`v_nielsen_derivado_negativo`**, que debe estar
   VACÍA: **revisarla tras cada carga de Nielsen**.
   ⚠ **El export del 2026-09-07 no lo puede leer openpyxl**: los 9 archivos fallan con
   `could not read stylesheet from None` y **no están corruptos** (son xlsx completos, con su
   `_rels/.rels`). Los lee `calamine`, y el loader ahora prueba los dos (`_excel_tolerante` en
   `cargar_bi_datasets.py`). El síntoma parece un archivo roto y no lo es.
1. ⚠⚠ **LOS MARKETS NO SE SUMAN, Y SUS NOMBRES ENGAÑAN** (re-medido 2026-08-06, el export
   trajo un market nuevo). La jerarquía **se midió, no se dedujo de los nombres**:

   ```
   NEW TOTAL SUPERMERCADOS + FARMACIAS  2.501.713.761.171   ← el universo MAYOR
     ├── NEW TOTAL COLOMBIA             2.017.542.626.003   ← ¡son SUPERMERCADOS!
     └── TOTAL COLOMBIA FARMACIAS         484.179.801.326
   TOTAL CO ECOMMERCE                     131.244.863.164   ← FUERA del combinado
   ```

   **`NEW TOTAL COLOMBIA` no es el total del país: es el canal de supermercados.** Dos
   pruebas: (a) 2.017.542.626.003 + 484.179.801.326 = 2.501.722.427.329 contra el combinado
   de 2.501.713.761.171 ⇒ **0,00035 %** de diferencia, y el e-commerce (131.245 M) no cabe
   en esa cuenta; (b) celda a celda, `(combinado − farmacias)` coincide con
   `NEW TOTAL COLOMBIA` **al peso en 74.804 de 75.381 celdas (99,23 %)**, con 0,00043 % de
   diferencia agregada. La contención es limpia: de las 56.815 celdas de farmacias, las
   56.815 tienen par en el combinado y hay **0 negativos**.
   ⇒ Sumar el combinado con farmacias o con supermercados **cuenta doble**. La intranet
   obliga a elegir UN market y `bi_nielsen_market` lleva la jerarquía medida, con
   `es_universo_total` ahora en el **combinado** (antes estaba, mal, en `NEW TOTAL COLOMBIA`).
   ⇒ **No hay market «supermercados derivado» y no debe crearse**: sería el mismo universo
   que `NEW TOTAL COLOMBIA` con otro nombre.
2. ⚠ **`Total Colombia Supermercados` (el viejo) no traía valor ni unidades** — 96.675 filas,
   el 100 % de ese market, solo servía para distribución. **Ya no viene en el export** (lo
   reemplazó el combinado el 2026-08-06) y su fila se conserva en la semilla solo como
   historia. ⭐ El combinado que lo sustituye **sí trae valor y unidades**: 79.917 de 79.917
   filas con dato en el archivo de BALSAMOS.
   ⚠ Y el export del 2026-08-06 **re-midió el e-commerce**: pasó de 20.355 a 48.733 filas y
   de 77.582 M a 131.245 M de valor, así que su share **no es comparable** con medidas
   anteriores a esa fecha (el share propio de mayo-2026 subió de 2,235 % a 2,577 % solo por
   eso). El de farmacias sí es comparable: su valor no se movió (484.179.801.326 antes y
   después).
3. ⚠ **La marca propia solo está medida en 2 de los 4 markets**: FARMACIAS (desde
   **2024-12-15**) y ECOMMERCE (desde **2024-12-22**). En `NEW TOTAL COLOMBIA` no
   aparece. Los 4 se exponen igual porque la hoja también sirve para estudiar mercados
   donde todavía no se entra (decisión de William) — pero un 0 % ahí significa **«aquí
   no nos miden»**, no «aquí no vendemos», y la intranet lo distingue.
4. ⚠ **El share por mes del informe MEZCLA AÑOS.** Su modo «MES» agrupa por número de
   mes ignorando el año: POCION sale con **2,17 %** en enero cuando su enero-2026 real
   es **4,56 %** — la mitad, porque enero-2024 y enero-2025 (donde la marca no existía)
   entran en la misma columna. Es el mismo error de forma que el «7 meses contra 12» de
   Ventas. El grano por defecto de la intranet es **año-mes**.
5. ⚠ **`dist_num` es un PORCENTAJE POR ÍTEM** (0,016 a 69,47), no una fracción ni un
   share: la suma por categoría/semana/market da **1.814 %**. No se suma ni se promedia
   entre ítems. Vive solo en `mv_nielsen_item_semana`.
6. ⚠⚠ **CORREGIDO (2026-08-06): el UPC de Nielsen SÍ es nuestro EAN — 18 de 18 (100 %).**
   Aquí decía que «no casa con ningún código propio (0 de 18)» y que la hoja era autónoma.
   **Era falso, y el error estaba en la prueba**: se comparó el UPC contra
   `dim_producto.codigo` (`PCN01`, el código INTERNO), que jamás iba a coincidir con un EAN
   de 13 dígitos. Contra `dim_producto.codigo_barras` (el `barcode` de Odoo, poblado el
   2026-08-06 — ver `sql/marts/33_producto_identificadores.sql`) casan **los 18**, exactos y
   sin normalizar nada.
   ⇒ El cruce **sell-out (Nielsen) ↔ sell-in (nuestras ventas)** es posible producto a
   producto, uniendo por `codigo_barras`. **Todavía NO está construido** (decisión de
   William: primero el identificador, el puente después): `mv_nielsen_item_semana` no trae
   `producto_id`. Quien lo necesite hoy lo une por EAN contra `v_lk_producto`.
   ⚠ Al construirlo habrá que decidir qué se hace con los ítems de la COMPETENCIA, que no
   tienen `producto_id` nuestro (son la mayoría de los 3.603 ítems del panel), y recordar
   que los **39 kits no tienen EAN**, así que por esta vía no aparecen.
7. ⚠ **NIELSEN NO USA UN NOMBRE ESTABLE PARA NUESTRA MARCA** (medido 2026-08-04). Además
   de `TONGOLE`, apareció **`PCN POCION`**: es **un** producto, `PCN POCION DEFENSA TOTAL
   ANTICASPA BOTELLA 450ML`, desde la semana que cierra el **08/03/26**, en FARMACIAS y
   ECOMMERCE, con ese nombre en **marca Y fabricante** (los 16 ítems de POCION traen
   fabricante `POCION`). Como `bi_nielsen_marca_propia` solo lista `'POCION'`, ese
   producto **no contaba como marca nuestra**: el share propio salía subestimado desde
   marzo-2026 y en el ranking aparecía como competencia.
   Se unifica en el **loader** (`cargar_bi_datasets.ALIAS_MARCA`), en las dos columnas —
   el grano de las dos MV incluye `fabricante`, así que unificar solo la marca dejaría la
   misma casa partida en dos. `marca_origen` conserva la etiqueta original y
   `mv_nielsen_item_semana` la expone. **Si aparece otra variante, es una línea en
   `ALIAS_MARCA` + recargar** (~8,5 min); no se usa una regla genérica de prefijo «PCN»
   porque fusionaría en silencio cualquier marca ajena que lo usara.
8. ⚠ **`periods` es `VARCHAR`: un `min()`/`max()` sobre él MIENTE.** Ordena
   alfabéticamente, así que `'1 sem 9-26 fin 01/03/26'` > `'1 sem 26-26 fin 28/06/26'`
   (`'9' > '2'`). Eso hizo creer que la serie de POCION terminaba el 01/03/26 y que
   `PCN POCION` la continuaba — falso: POCION llega al 28/06/26. Para cualquier rango,
   `to_date(split_part(periods, 'fin ', 2), 'DD/MM/YY')`, que es lo que ya hacen las dos MV.
9. ⚠ **La carpeta de Drive se mantiene A MANO** (3 archivos por categoría). Subir el
   export nuevo **sin borrar el anterior** duplica semanas, y el daño es asimétrico:
   `mv_nielsen_item_semana` fallaría al refrescar (índice único) pero
   **`mv_nielsen_semana` doblaría los valores en silencio** (agrega con `GROUP BY`). El
   loader lo detecta antes de cargar y **aborta**; `--seco` lo comprueba sin escribir.
10. ⚠⚠ **EL EXPORT ES UNA VENTANA MÓVIL DE 164 SEMANAS, Y LA RECARGA BORRA LO QUE SE CAE
    DEL BORDE** (medido 2026-08-04). El export del 30-jul iba de **2023-05-14** a
    2026-06-28; el del 4-ago va de **2023-06-11** a 2026-07-26 — **las mismas 164 semanas**:
    entraron 4 nuevas y **se cayeron las 4 primeras de 2023**. Como `bi_nielsen` se recarga
    completa (`if_exists='replace'`), esas semanas **desaparecieron de la base** y no hay
    forma de recuperarlas salvo volver a exportarlas de NielsenIQ.
    Hoy se acepta: el panel mira mercado, no serie larga, y 3 años rodantes bastan. **Si
    alguna vez se necesita historia más allá de la ventana, hay que cambiar la estrategia de
    carga a acumulativa** (UPSERT por la clave natural en vez de reemplazo) — decisión de
    negocio, no la toma el loader por su cuenta. Es también el motivo por el que los importes
    de §11.2 se mueven de un export a otro.

### 11.4 Objetos

| Objeto | Filas | Para qué |
|---|---|---|
| `mv_nielsen_semana` | **256.072** | share, ranking y series (agregada, sin `item` ni `dist_num`) |
| `mv_nielsen_item_semana` | **636.106** | ranking de productos y `dist_num` (grano de ítem) |
| `bi_nielsen_market` | 6 | metadatos: cuál es el total, cuál trae valor, cuál tiene detalle por ítem |
| `bi_nielsen_marca_propia` | 1 | las marcas de la casa, para no cablear 'POCION' en el código |
| `v_nielsen_derivado_negativo` | 0 | guardarraíl del **operador** del DW — ⚠ NO concedida a `intranet_ro` |

`bi_nielsen` **crudo sigue negado** a `intranet_ro`.

#### ⚠⚠ `tiene_detalle_item` — la señal que la intranet TIENE que mirar (2026-09-07)

`bi_nielsen_market` publica **`tiene_detalle_item BOOLEAN`**, y hoy está en **`FALSE` en un solo
market: `SUPERMERCADOS (derivado)`**. Significa que ese universo **no existe en
`mv_nielsen_item_semana`** (que solo tiene 3 markets), porque se calcula restando dos universos y un
`COUNT(DISTINCT item)` **no se puede restar**.

Se consume **igual que `tiene_valor`**: si está en `FALSE`, los paneles que bajan al grano de producto
(ranking por ítem, share por ítem, `dist_num`, el conteo de productos de los KPI y el de `comparar`)
devuelven **`no_calculable` con su razón**, nunca un `0` ni un «sin datos con estos filtros» — eso
último culpa al usuario de una limitación del dataset y le hace quitar filtros para siempre.

⚠ Va en la **tabla** y no derivado con un `EXISTS` en la intranet: son metadatos del contrato, y un
`EXISTS` sobre las 636 k filas del detalle se pagaría en cada petición. Mismo espíritu que
`tiene_valor`. La columna se añade con `ALTER TABLE … ADD COLUMN IF NOT EXISTS`, así que **la tabla no
se recrea y el `GRANT` no se pierde**: no hay que re-ejecutar `24_rol_intranet.sql` por esto.

⚠ Los dos markets retirados (`NEW TOTAL COLOMBIA`, `Total Colombia Supermercados`) conservan
`tiene_detalle_item = TRUE` a propósito: describe cómo eran cuando existían, y da igual porque salen
con **`con_datos = FALSE`** (0 filas en la MV) y el selector los puede ocultar por ahí.

### 11.5 Lo que la intranet hace distinto del informe (autorizado)

- **Mercado de selección única, sin «Todas»**: mata el mercado inflado del 27 %.
- **La matriz de share arranca en «año y mes»**; el modo «mes» se conserva para
  estacionalidad pero **avisa** de lo que le hace a una marca nueva.
- **Aviso cuando el universo no mide la marca propia**, con la fecha desde la que sí.
- **Supermercados marcado «solo distribución»**: sus paneles de valor devuelven `null`
  con la razón, no ceros.
- **El crecimiento es 52 semanas contra las 52 anteriores** (estándar del panel) y se
  rotula. Da **25,43 %** en farmacias; el «30,27 %» del informe **no se deduce** de
  ninguna combinación de los datos — mismo caso que el «Ingreso esperado» de Ventas.
- **El share «entre competidores» y el share DEL MERCADO se muestran los dos**, más el
  peso del grupo. Medido: POCION es el 31,02 % de su grupo pero el **2,34 %** del
  mercado, y el grupo entero pesa el 7,55 %. Sin ese contexto el 31 % engaña.

### 11.6 Cambio de fuente de la LÍNEA de producto (2026-07-30)

⚠ **`v_lk_producto.linea` ya NO sale de `bi_lineas`** (el Excel «LINEAS Y CATEGORIAS»)
sino del **árbol de categorías de Odoo** (`dim_producto.categoria`). Decisión de
William: la fuente de verdad es Odoo. Y medido, además es mejor:

```
                          bi_lineas (Excel)   dim_producto.categoria (Odoo)
cobertura del valor ....      94,43 %              100,000 %  en 2024/25/26
productos sin línea ....        5                     0
líneas .................       12                    10
```

Los 5 que el Excel no tenía sí están en Odoo: **PCN32/33/36 → «Línea Control Caspa»**
(una línea entera que al Excel le falta) y **PCN34/35 → «Anti Caída»**. Las cifras
coinciden: Reparación da **31.410.481.087** en 2025 contra los 31.410.435.978 de
TRADICIONAL. La única diferencia de granularidad es que Odoo agrupa en «Especializada»
lo que el Excel parte en BITE ME + LANZAMIENTO + BOOSTER + PERFUME (suman lo mismo).

La normalización quita el prefijo `Inventario/Producto Terminado( Importado)?/` y luego
el `Línea `/`Linea ` inicial, porque el árbol de Odoo es inconsistente. Verificado: no
hay colisiones.

⚠ **Desapareció el eje «categoría de producto»** (SHAMPOO, MASCARILLA, TRATAMIENTO,
CREMA DE PEINAR, PERFUME, VIAJERO): solo existía en el Excel. El árbol de Odoo tiene
**tres niveles** y no llega a ese detalle, y el ETL solo lee `id, default_code, name,
categ_id` de `product.product`. **No se deduce del nombre del producto** — un renombre
le cambiaría la categoría sola. Vuelve el día que el negocio añada un nivel al árbol de
Odoo o etiquetas de producto.

⚠ **`bi_lineas` ya no la mira ningún objeto concedido a la intranet.** No se borra (el
ETL la carga y el `.pbix` la usa), pero antes de volver a engancharla, leer esto.

---

## 12. Fase 5 — hoja de CUENTAS CLAVE (2026-07-31)

Sell-in contra sell-out por retailer. DDL en `sql/marts/29_cuentas_clave_dashboards.sql`;
`GRANT` en `24_rol_intranet.sql` (re-ejecutarlo **después** del 29).

El ETL ya estaba hecho y validado (`cargar_cuentas_clave.py`, ver
`docs/cuentas_clave_migracion.md`): esta fase **no lo toca**. Lo único que faltaba era la
capa curada y el permiso — los tres volcados son `VARCHAR(512)` y estaban negados al rol.

### 12.1 El dataset

| Origen | Filas | Clientes | Notas |
|---|---:|---:|---|
| `bi_cuentas_clave_ventas` | 60.515 | 10 | 2024-12-01 → 2026-06-30 · 35 productos |
| `bi_inventario_cclave` | 4.303 | 8 | **una sola foto** (`_loaded_at` 2026-07-23) |
| `bi_tiendas_cclave` | 1.155 | 11 | catálogo de tiendas |
| `bi_cuentas_clave` (BASE) | 57 | — | mapeo de códigos por retailer |

Calidad medida antes de escribir el DDL: **0 filas mal formadas** en los casts de
`unidades`, `inventario` y `maximo`; **0 huecos** en fecha, producto, tienda e `id_tienda`.

### 12.2 Empalmes verificados

| Empalme | Resultado |
|---|---|
| `producto` → `dim_producto.codigo` | **35 de 35** extrayendo el código de `[COD] NOMBRE` |
| `cliente` → `tercero_id` **por semilla** | **11 de 11** — ⚠ por nombre era una trampa, ver 12.4.9 |
| `id_tienda` ventas → catálogo | **1.128 de 1.128** (normalizado) |
| `id_tienda` inventario → catálogo | **315 de 315** (normalizado; en crudo 155) |

⚠ La normalización (`UPPER` + colapsar espacios) **no es cosmética**: el volcado de
inventario conserva la caja original («Locatel Calle 100») y ventas y el catálogo la traen
en mayúsculas. Sin normalizar, el inventario pierde **la mitad** de sus tiendas y ningún
error lo delata.

### 12.3 Cotejo contra el informe

El sell-out por cliente cuadra con los números de control del `.pbix` (snapshot
2026-07-22): **9 de 10 exactos** y NOVAVENTA con −2 uds, el desvío ya documentado del ETL.

    FARMATODO 212.665 · BRECCIA 18.016 · LEOPHARMA 18.851 · LUCEGO 11.788
    LIFE 8.375 · PROSALON 7.782 · PASTEUR 7.463 · SURTI 3.514 · LASKIN 2.354
    NOVAVENTA 534.466 (control 534.468)

### 12.4 Las trampas (el detalle está en la cabecera del 29_*.sql)

1. **El sell-out NO trae pesos.** `valores` viene vacía en los 10 retailers, así que la MV
   **no la expone** y la hoja entera se mide en unidades — el sell-in también.
2. **Cada retailer cierra en un mes distinto** (NOVAVENTA 2025-10 … LEOPHARMA 2026-06).
   Cualquier ratio tiene que recortar los dos lados a la ventana con sell-out **de ese
   cliente**: sin recortar, 2026 da un 6 % falso. Recortado: total **79,0 %**, y por
   retailer entre 44,7 % y 125,3 %. Es el bug del `.pbix`, donde el sell-out ignora el
   filtro temporal.

2b. ⚠⚠ **Un ratio > 100 % NO es necesariamente un error**, y esto corrige lo que parecía
   obvio. LUCEGO da **125,3 %** con la ventana bien recortada porque **compró 33.694 uds
   antes** de que su reporte de sell-out existiera (202505-202510, reporte desde 202511):
   está vendiendo inventario acumulado, y eso es un dato útil. Lo que sí es un caso aparte
   es el **sell-in ≤ 0** (LUCEGO 202601 = −175 netos por devoluciones): ahí el ratio no
   existe y hay que decirlo. El ratio se lee como *sell-through de la ventana*, y el
   sell-out empieza cuando empieza el REPORTE del retailer, no la relación comercial.
3. **`id_tienda` = CLIENTE ‖ NOMBRE_TIENDA** con cajas distintas por origen (ver 12.2).
4. **El inventario es una FOTO**, no una serie: `foto_at` dice de cuándo.
5. **`vendedor` viene vacío al 100 %** y `sucursal` casi; no se exponen.
6. **96 filas con unidades negativas** son devoluciones y se conservan.
7. **`maximo` SOLO lo entrega FARMATODO** (2.006 filas de 4.287). Los otros 7 mandan el
   texto `'0'`, que no es vacío — una cuenta de «celdas con dato» lo daba por poblado.
   `llenado_pct` lleva `NULLIF(SUM(maximo), 0)`: para ellos es NULL, que significa «no
   sabemos cuánto cabe» y no «el anaquel está vacío».
8. **Dos tiendas de LASKIN venden y no están en el catálogo.** La cobertura parte del
   catálogo, así que no pasa del 100 %, pero el catálogo no es exhaustivo. LASKIN es
   además el de peor cobertura: 15 de 27.
9. ⚠⚠ **El cliente NO se empalma por nombre.** Hay **cuatro «FARMATODO»** en
   `dim_tercero`, y el que casa por nombre EXACTO con el sell-out («FARMATODO COLOMBIA
   SA», sin puntos, id 388191) es un duplicado **con cero ventas**; el que factura es
   «FARMATODO COLOMBIA S.A» (id 268476). El empalme por nombre dejaba al mayor retailer
   del panel —212.665 uds de sell-out— con sell-in 0 y sin ratio, **sin dar ningún
   error**. Con el tercero correcto sale al 78,5 %, en línea con el resto. Por eso el
   empalme va por la semilla **`bi_cclave_cliente`**, verificada uno a uno: los otros 9
   coincidían con su nombre, pero eso era suerte, no un contrato.

### 12.5 Objetos expuestos

    mv_cclave_venta_mes    sell-out: cliente x mes x producto x tienda (35.081 filas)
    mv_cclave_inventario   inventario en tienda, con llenado_pct (4.287)
    mv_cclave_tienda       catálogo de tiendas: el DENOMINADOR de la cobertura (1.155)
    bi_cclave_cliente      semilla: retailer -> tercero_id (11 filas, verificadas)
    bi_cclave_ciclo        semilla: dias de reposicion por retailer — nace VACIA

Las cuatro con `GRANT SELECT` a `intranet_ro`. Los cuatro volcados crudos **siguen
negados** (verificado). Refresco en el tick `:00` (`MVS_CCLAVE`).

⚠ `mv_cclave_tienda` es una MV propia y no un `SELECT DISTINCT` sobre las ventas a
propósito: si el denominador de la cobertura fueran las tiendas que vendieron, la
cobertura sería siempre 100 % y el panel no diría nada.

### 12.6 Dato de negocio que falta

**`bi_cclave_ciclo` nace vacía.** El «Stock Sugerido» del informe usa una tabla
`DIAS_INVENTARIO` (ciclo 8/15/80 días) **cableada con `Table.FromRows` dentro del `.pbix`**:
no existe en ninguna base. Hasta que el negocio la llene, la intranet devuelve «no
calculable» con la razón. Un ciclo inventado daría un stock sugerido con aspecto de dato.

Y **ZAR IMPORT (Ecuador) tiene inventario (51.210 uds) y 2 tiendas, pero cero sell-out**:
el ETL lo deja fuera a la espera de un acceso directo roto en Drive
(`SEGMENTO DE CLIENTES.xlsx`). Su cobertura es 0 % y eso es un dato, no un hueco.

### 12.7 Fuera de alcance

- **Cartera** ya no está pendiente: se construyó en la fase 6 (§13).
- El `.pbix` no se toca (decisión de William: Power BI es transitorio).

---

## 13. Fase 6 — hoja de CARTERA (2026-08-01)

DDL en `sql/marts/30_cartera_dashboards.sql`. Expone `marts.v_cartera` —que la intranet
**no puede leer**— como una sola vista materializada.

### 13.1 Objeto expuesto

| Objeto | Grano | Filas | Para qué |
|---|---|---|---|
| `mv_cartera_saldo` | línea de CxC (`linea_id`) | 6.023 | saldos, vencimiento, responsable |
| `bi_cartera_tipo_credito` | tipo de cliente | 14 | qué es cartera de crédito y qué no |
| `bi_cartera_responsable` | cliente / tipo / default | 69 | quién cobra |

`GRANT` en `24_rol_intranet.sql`, que hay que **re-ejecutar después** del 30.

### 13.2 Por qué se concede la MV y no la vista

⚠⚠ **`v_cartera` expone `identificacion`, o sea el NIT del tercero**, y por eso está
negada a `intranet_ro`. La MV **no propaga esa columna**. No añadirla: la hoja no la
necesita y sería dato personal saliendo a una app web.

### 13.3 Lo que se midió (2026-08-01)

```
v_cartera .......... 6.018 filas · 595 terceros · 836 documentos · 9.135.510.346
  entry ............ 5.738 filas · solo   142 con vencimiento
  out_invoice ......   240 filas ·        240 con vencimiento (100 %)
  out_refund .......    40 filas ·         40 con vencimiento (100 %)
saldo negativo ..... 2.945 filas · −4.922.033.134 · 475 terceros
empresas ........... HFA 4.011 / 639.925.131  ·  PCN 2.007 / 8.495.585.215
```

Los cuatro bloques de la hoja **suman exactamente el total** (verificado en la prueba del
DDL): anticipos −4.922.033.134 + cartera con mora 6.763.624.037 + crédito sin vencimiento
2.857.493.532 + fuera de crédito 4.437.171.641 = **9.136.256.076**.

### 13.4 Las decisiones que hay que respetar

1. ⚠⚠ **Solo las facturas admiten mora.** `fecha_vencimiento_key` es
   `account.move.line.date_maturity`, y Odoo solo la calcula cuando hay término de pago.
   Los `entry` (recibos, reclasificaciones, ajustes) no lo tienen: 142 de 5.738. La MV
   publica `admite_mora` y la hoja separa los dos mundos. El pipeline viejo lo resolvía con
   `Numero.str.startswith('F')`, que además se comía los anticipos sin decirlo.
2. ⚠⚠ **`tipo_cliente` no es `categoria`.** La vista expone el valor **crudo** de Odoo;
   `categoria` ya está normalizada por `map_categoria` y nunca es nula. Filtrar por una o
   por otra da conjuntos distintos. El pipeline de cartera siempre usó el crudo.
3. ⚠ **No todo lo que hay en cartera es cartera de crédito**, y lo que sobra no se
   descarta: son 4.437 MM. `CLIENTE` (contado, 2.260 MM), `Proveedores` (1.020 MM),
   `(sin tipo)` (−3.223 MM, casi todo asientos sin cliente) y hasta un
   `Wrote Judge.me web review` que es basura literal de Odoo. La semilla los registra
   **con su motivo** para que la hoja pueda explicarlos.
4. ⚠ **Los negativos son anticipos y van aparte, sin netear** (decisión de William). Un
   anticipo no cancela una factura vencida; netearlos escondería mora real.
5. ⚠ **El aging NO se materializa.** `dias_atraso` depende de HOY: congelarlo en el
   refresco haría que, pasada la medianoche, la hoja mostrara la mora de ayer. La MV trae
   `fecha_vencimiento` y `dias_credito` (estables) y el corte lo hace la intranet contra
   `CURRENT_DATE`.
6. ⚠ **El responsable no existía en el almacén.** El `.pbix` repuntó su tabla `Cartera` a
   `v_cartera` y perdió la columna: hoy es `Table.AddColumn(ORD, "RESPONSABLE", each null)`.
   Se modela en `bi_cartera_responsable`, con precedencia **cliente > tipo > default**, y
   arranca desde el último volcado real del pipeline (2026-07-23): **DIANA RIOS, DANIELA
   DURAN y SHELLSY VELASCO**. Resuelto: 337 filas con dueño por 8.542 MM, y 5.686 sin
   dueño por 593 MM (casi todo asientos sin tercero).
   ⚠⚠ **Ese `INSERT` de arranque solo corre si la tabla está VACÍA** (2026-08-03). El
   `ON CONFLICT DO NOTHING` parecía suficiente y no lo era: los índices únicos son
   **parciales y por nivel**, así que una fila del volcado a nivel *cliente* no colisiona
   con una del Excel a nivel *tipo de cliente* y se inserta al lado — y con la precedencia
   `tercero_id > cliente > tipo_cliente`, **gana la del volcado**. Re-ejecutar el fichero
   (que la propia cabecera manda hacer al tocar la MV) revertía los responsables al estado
   del 2026-07-23, en verde y sin un error. La fuente de verdad es la hoja `Responsables`
   y quien la carga es `cargar_cartera_responsables.py`.
   ⚠⚠ **Nada de esto existe desde el 2026-08-04 (f)**: la tabla, el loader y la hoja se
   eliminaron. El responsable lo calcula la intranet desde sus grupos de ventas, y esta MV
   ya **no publica `responsable` ni `ubicacion`**. El puente entre los dos vocabularios es
   la columna `categoria` de `bi_cartera_tipo_credito`.
7. ⚠⚠ **Una nota débito se disfraza de factura y nace vencida** (2026-08-03). Odoo las
   emite con `move_type = 'out_invoice'`, idéntico a una factura, y **sin término de
   pago**: `date_maturity = date`, cero días de crédito. Pasan `admite_mora` y entran
   directas en «61-90» o peor. Medido: `NDY4` (NOVAVENTA, **55.569.759**, «FE7281, Ajuste
   por precio») era el **48 % de la mora de DIANA RIOS** y el **98 % de su rango 61-90**.
   · Lo único que las distingue es el **diario** (`dim_diario.codigo IN ('NDY','NDEXP')`,
     por código y no por nombre — misma regla que `14_ventas.sql` y `25_nd_factura.sql`),
     y `v_cartera` **no propagaba `diario_id`**. Ahora publica `es_nota_debito` y
     `documento_origen`, y la MV los arrastra.
   · ⚠ `v_cartera` está definida **dos veces** (`06_cartera_en_hecho.sql` y
     `07_widen_text.sql`, que corre después y **gana**). Las dos tienen que coincidir.
   · **Sí son deuda**: la hoja las saca de la cola de cobro, no de la vista. La MV solo
     las marca; quien decide es la intranet.

### 13.5 Rangos de mora

Se conservan los cortes del informe, incluidas sus rarezas: `Corriente` es **menos de −7
días y también 1…10**, `Proximo` es −7…0 (el día 0 cae aquí, no en Corriente), y luego
`11_30`, `31_60`, `61_90`, `90+`. No es un error de transcripción; cambiarlos haría que la
hoja no cuadrara con el correo que cartera lleva años recibiendo.

### 13.6 Refresco

`MVS_CARTERA` en `refrescar_mv_dashboards.py`, en el tick `:00`. Sale del hecho contable
—que sí se actualiza cada 15 minutos— pero la cartera se gestiona por días y una factura no
cambia de rango de mora en un cuarto de hora.

### 13.7 Fuera de alcance

- Los **días de crédito pactado** del exterior seguían cableados en el notebook
  (`DROGUERIA CORPORACION LIFE` 120, `C&L SOLUTIONS` 120, `ZAR IMPORT` 100,
  `DISTRIBUIDORA LEOPHARMA` 120). No se portan todavía: hoy esas facturas usan el
  `date_maturity` de Odoo, que es lo que la contabilidad tiene registrado.
- `bi_cliente_credito` (días de CxC y saldo de anticipo por cliente) sigue **sin portar**:
  alimenta la proyección de flujo de caja, que es de la hoja de Contabilidad (§9).
- Las 12 líneas con `estado_pago = 'paid'` y saldo distinto de cero **se conservan**: son
  facturas de exportación con residuos de redondeo de divisa (la mayor, 323.844).

---

## 14. Fase 7 — hoja de MARKETING (2026-08-03)

DDL en `sql/marts/31_marketing_dashboards.sql`. Alimenta `/dashboards/marketing` de la
intranet (Resumen · Plataformas · Embudo · Diario), que porta el artefacto que marketing
tenía en Cowork y que guardaba todo en el `localStorage` de un navegador.

### 14.1 Objetos expuestos

| Objeto | Grano | Filas hoy | Para qué |
|---|---|---|---|
| `mv_marketing_gasto_dia` | fecha × país × plataforma | 0 | gasto YA convertido, compras y ROAS auto |
| `mv_marketing_web_dia` | fecha × país | 0 | venta, pedidos, sesiones e impresiones |
| `mv_marketing_atribucion_dia` | fecha × país × canal × fuente | 0 | venta atribuida por canal |
| `bi_marketing_pais` | país | 3 | catálogo: moneda, zona horaria, ids de Shopify/GA4/GSC |
| `bi_marketing_cuenta` | país × plataforma | 8 | **qué plataformas tiene cada país** |
| `bi_trm_dia` | fecha | 73 | tasa de cambio diaria (NO se concede) |

`GRANT` en `24_rol_intranet.sql`, que hay que **re-ejecutar después** del 31.

Las tres MV nacen **vacías**: solo la TRM tiene fuente funcionando. Ver §14.7.

### 14.2 Por qué la conversión de moneda vive en la MV y no en el loader

⚠⚠ El artefacto tenía la TRM en **una casilla de texto con `4000` por defecto**, global y
sin fecha. Las cuentas de Meta y Google de **Ecuador facturan en COP** mientras Ecuador
reporta en USD, así que todo su gasto y su ROAS colgaban de ese número.

Medido el 2026-08-03: **la TRM real es 3.144,14**, no 4.000. Un gasto de 1.000.000 COP se
reportaba como US$250 cuando son US$318 — o sea que el artefacto **subestimaba la
inversión de Ecuador un 21 % e inflaba su ROAS un 27 %**.

Por eso el loader guarda **solo la moneda nativa** y la conversión la hace
`mv_marketing_gasto_dia` contra `bi_trm_dia`, con la tasa vigente de cada día. Corregir
una TRM re-convierte el histórico en el siguiente refresco, en vez de dejar un número malo
petrificado. La MV publica `trm_usada` para que la cifra sea auditable.

⚠ La tasa se busca con la **vigente más reciente ≤ fecha**, no con la del día exacto: la
serie de datos.gov.co publica vigencias (la del viernes rige hasta el domingo) y con un
join directo el gasto del sábado saldría sin convertir.

### 14.3 Lo que se midió (2026-08-03)

```
TRM cargada ................. 73 dias (2026-06-01 -> 2026-08-02)
TRM vigente hoy ............. 3.144,14 COP/USD   (el artefacto usaba 4.000)
paises activos .............. 3   CO (COP) · EC (USD) · RD (USD)
cuentas de publicidad ....... 8   CO 3 · EC 3 · RD 2  (RD no tiene TikTok)
hechos ...................... 0   las 4 fuentes esperan credenciales
```

### 14.4 Las decisiones que hay que respetar

1. ⚠⚠ **`NULL` no es cero.** `sesiones`, `usuarios`, `impresiones`, `clics` y
   `posicion_media` son anulables a propósito: GA4 y Search Console solo entregan desde
   que se les concedió acceso. El artefacto mostraba «0 sesiones sobre una meta de
   18.000» —semáforo rojo permanente sobre un dato inexistente—. Si el loader escribe 0,
   la hoja vuelve a mentir.
2. ⚠ **Qué plataformas tiene un país sale de `bi_marketing_cuenta`**, no de las filas con
   gasto. RD no tiene TikTok: en el artefacto eso estaba cableado en TRES sitios del
   JavaScript. **La ausencia de fila ES el dato.**
3. ⚠ **Shopify, GA4 y Search Console NO son «plataformas»**: sus identificadores van en
   columnas de `bi_marketing_pais`. Como filas de `bi_marketing_cuenta`, la intranet los
   pintaría como una cuarta tarjeta de publicidad con su ROAS.
4. ⚠ **El día en curso no se carga.** Las cuatro fuentes lo entregan incompleto. La
   intranet cuenta con ello: su cálculo del ritmo divide entre **días con dato**.
5. ⚠ **`canal` tiene que coincidir EXACTAMENTE** con `bi_marketing_cuenta.plataforma`
   (`Meta`, `Google`, `TikTok`): la intranet cruza por igualdad de cadena, y un
   `facebook` aquí contra un `Meta` allí deja el ROAS last-click en null sin avisar.
6. ⚠ **Las compras auto-reportadas se solapan y no se suman.** El mismo pedido lo
   reclaman Meta y Google; su suma supera los pedidos reales de Shopify. Se guardan tal
   cual y la intranet las publica con su aviso. El «ROAS prorrateado» del artefacto —que
   repartía toda la venta usando esas conversiones— **no se portó**.

### 14.5 Las tres capas

```
bi_marketing_pais / bi_marketing_cuenta   config, se teclea en el SQL
bi_trm_dia                                 la llena cargar_marketing.py
bi_marketing_*_dia                         aterrizaje: lo que dijo cada API
mv_marketing_*_dia                         lo que lee la intranet
```

No es ceremonia: es lo que permite recargar la TRM y que el gasto convertido se corrija
solo, y lo que deja tipar de verdad en vez de heredar el `VARCHAR(512)` de
`DBLoader.cargar` (el problema que las hojas 28 y 29 tuvieron que arreglar después).

⚠ El aterrizaje **NO se concede** a la intranet: está en la moneda de la cuenta, y leerlo
directamente daría un ROAS ~4.000 veces mayor sin que nada lo delatara.

### 14.6 Refresco y carga

`MVS_MARKETING` en `refrescar_mv_dashboards.py`, tick `:00`. Las tres son independientes
entre sí: no hay orden que respetar.

`cargar_marketing.py` se engancha en el **paso 2b** de `run_dw.py`, entre el cierre y el
refresco de MV. ⚠ Va antes del refresco: al revés, `mv_marketing_gasto_dia` convertiría el
gasto de hoy con la TRM de ayer. ⚠ El import es **perezoso**: `cargar_marketing` necesita
`requests` y las librerías de Google, y un `ImportError` en la cabecera dejaría caído todo
el ETL de Odoo.

### 14.7 Fuera de alcance

✅ **Funcionan la TRM y el GASTO PUBLICITARIO** (2026-08-05). `SUPERMETRICS_API_KEY` y
`SUPERMETRICS_TEAM_ID` ya están en el `.env`, y `gasto_publicidad` está implementado y
**probado contra la API real**: 1.296 filas desde 2026-01-01, con la conversión por TRM
verificada (EC/Google 18.636.076 COP → 5.197 USD a 3.590,95).

⚠⚠ **Los otros tres conectores son ESQUELETOS SIN IMPLEMENTAR**, no «escritos sin probar».
La diferencia importa y costó una sesión: tienen firma y comprueban su credencial, pero **no
hay código que llame a esas APIs**, así que poner la credencial no los enciende — el cron
sale verde con cero filas. Siguen pendientes Shopify, GA4 y Search Console.

No hay credencial de GA4, Search Console ni Shopify en este repo. El `google_credentials.json`
que existe es una cuenta de servicio con **un único scope, `drive.readonly`**; sirve como
identidad (mismo `client_email` que dar de alta en GA4 y Search Console) pero los scopes
se piden en código y las APIs hay que habilitarlas en el proyecto `loginlapocion`.

⚠ Y falta sembrar `ga4_property_id` y `gsc_site_url` en `bi_marketing_pais`: hoy están **NULL
en los tres países**, así que esos dos conectores se rendirían aunque tuvieran credencial.

Consecuencia mientras siga así: la hoja muestra **inversión** pero no venta, y el ROAS del
Resumen vuelve `null` **con su razón** — nunca un 0, que sería mentira.

Lo que hace falta para encenderlos, paso a paso, está en el repo de la intranet:
`docs/dashboards/marketing-contrato.md` §0 Fase A. El bloqueante duro es confirmar que hay
**plan de API de Supermetrics**: el conector de Cowork es interactivo y no sirve para un cron.

---

## 12. Hoja de COMPRAS

Referencia del negocio: el informe de Odoo *Contabilidad > reportes > asientos compras con OC*
(filtrado por año completo). DDL: `sql/marts/34_compras.sql` (vistas y dimensión de OC) y
`sql/marts/35_compras_dashboards.sql` (las 4 MV). Aplicada 2026-08-12.

### 12.1 El dataset

`in_invoice` 71.850 líneas / **17.875 documentos** + `in_refund` 2.526 / 642, desde **2024-06-01**.
De ahí **31.823 líneas de BASE** (las que no son CxP, IVA ni retención) por **114.916.771.540**.

### 12.2 Las tres lecturas del valor (todas en COP)

⚠⚠ **NO se suman entre sí: es el mismo dinero leído de tres formas.**

| columna | qué es | histórico |
|---|---|---|
| `compra_subtotal` | base, **sin** impuestos ← la medida de COMPRAS | 114.916.771.540 |
| `compra_subtotal_con_iva` | base + IVA (**2408**) | 132.791.942.459 |
| `compra_total_pagado` | base + IVA − retenciones = lo que se le **paga** al proveedor | 126.975.470.248 |

Retenciones: **2365** retefuente · **2367** reteIVA · **2368** reteICA. CxP: **2205** nacionales ·
**2210** exterior. La retención se le retiene al proveedor y se consigna a la DIAN por él: reduce lo
que se paga, **no** lo que se compra.

### 12.3 Las trampas del dataset

1. ⚠⚠ **SOLO EL 14,9 % DE LAS LÍNEAS TIENE ORDEN DE COMPRA** (4.748 de 31.820). Por eso el informe
   de Odoo se llama «con OC»: el 85 % del gasto se contabiliza sin orden. El hecho cubre TODAS las
   compras y `tiene_oc` marca el subconjunto ⇒ **Lead Time y total de OC hablan del 15 %**, y el
   tablero tiene que decirlo o alguien leerá «lead time 13 días» como si aplicara a todo.
2. ⚠ **La base de una compra NO está en una sola clase** (ventas es todo clase 4): inventario **14**
   69.422 M · gastos **52/53/51** 39.337 M · costo **61** 1.262 M · activos fijos **15/16/17**
   3.813 M. La base se define como «todo lo que no sea 22/23/24», así que una cuenta de gasto nueva
   entra sola. `clase_codigo`/`grupo_codigo` están en el grano para poder separar (p. ej. dejar fuera
   la inversión en activos fijos).
3. ⚠ **Lead Time = confirmación → llegada real** (`date_approve` → `effective_date`), poblado en
   **859 de 1.066 OC (81 %)**: mediana **13 días**, media 21,9, máx 208, **0 negativos**. Las 859 son
   **todas** de estado `purchase`. **NO se rellena** con la fecha prevista ni con hoy. `dias_vs_prevista`
   mide **puntualidad**, que es otra pregunta.
4. ⚠ **Para «total OC realizadas» filtrar `es_confirmada`**: de las 1.066 hay **135 canceladas**, 5
   borrador y 1 enviada.
5. ⚠ **12 % de las líneas de base no tienen producto** (servicios, arriendos, honorarios) → caen en
   `'(sin producto)'`. Un arriendo no es un producto: no es un hueco de datos.
6. ⚠ **La variación vs año anterior solo es limpia en 2026 vs 2025.** Las compras arrancan
   2024-06-01, así que **2025 vs 2024 compara 12 meses contra 7**.
7. ⚠ **`mv_compras_recompra` lleva columna `nivel` y sus niveles NO se suman** (proveedor / producto /
   proveedor_producto): un `COUNT(DISTINCT documento)` no se rueda hacia arriba. «Una compra» = un
   **documento**. `dias_recompra_prom` es **NULL** con una sola compra — no hay intervalo, y eso no
   es cero.
8. ⚠ **Los conteos de `mv_compras_kpi_mes` son `COUNT(DISTINCT)` y no son aditivos**: no sumar
   `proveedores` ni `productos` entre meses ni entre empresas.
9. ⚠ **La relación hecho ↔ línea de OC es MUCHOS A UNO**: 4.748 líneas del hecho apuntan a 2.215
   líneas de OC (facturación parcial) ⇒ agregar el hecho antes de comparar pedido vs facturado.
10. ⚠ **8 de 18.517 documentos no cuadran** (99,957 % sí, al peso), y concentran 96.574.028
    (0,084 %): son facturas de compra que además llevan movimientos de inventario dentro del mismo
    documento (`143510` transformación, `146535` tránsito, `613538` costo Kids). Se aíslan en
    **`v_compras_descuadre`** para contabilidad, no se reportan. Y 4 líneas de valor **0** dan
    `con_iva` NULL (factor indefinido sobre base 0): no afectan ninguna suma.
11. ⚠ **`dim_orden_compra.monto_*` viene en la MONEDA DE LA OC** (hay compras al exterior: cuenta
    2210, 1.612 líneas por 8.945 M COP). Para valor en pesos usar `contabilizado_subtotal` de
    `mv_compras_oc`, que sale del hecho. Por eso la dimensión cruda **no** se concede a la intranet.

### 12.4 Objetos

| Objeto | Filas | Para qué |
|---|---|---|
| `mv_compras_mes` | 11.594 | valor y cantidad por mes × empresa × proveedor × producto × categoría × clase; top-N, participación y variación |
| `mv_compras_kpi_mes` | 34 | conteos DISTINTOS (documentos, proveedores, productos, OC) |
| `mv_compras_oc` | 1.066 | Lead Time, estado, pedido vs facturado |
| `mv_compras_recompra` | 6.841 | recompra y frecuencia en 3 ejes |

`v_compras_producto`, `v_compras_bi` y `dim_orden_compra` **siguen negadas** a `intranet_ro`.
**Refresco: en CADA tick** (7,8 s medidos, +8 % sobre el tick ligero) — el origen es el hecho, que
cambia cada 15 minutos.

---

## 15. `v_lk_tercero_contacto` — el puente TELÉFONO → TERCERO (2026-09-29)

⚠ **No es una hoja de tableros.** Es el único objeto de esta lista que no alimenta un gráfico: lo
consume el **cargador de conversaciones de WhatsApp** de la intranet, para saber cuál de los que
escriben ya es cliente.

⭐ **Por qué existe, y por qué así.** La intranet pidió acceso para ese cruce. La alternativa que se
barajaba era darle **credenciales de Odoo**: el ERP entero y con capacidad de escritura. Una vista de
solo lectura sobre `marts` que expone **dos columnas** es estrictamente menos superficie. La decisión
fue conceder esto y **no** las credenciales.

⚠⚠ **ES EL PRIMER OBJETO CON DATO PERSONAL AL ALCANCE DE `intranet_ro`.** Hasta este cambio el rol no
llegaba a **ni una** columna de PII — ni cédula, ni teléfono, ni correo (medido sobre los 44 `GRANT`
del `24_rol_intranet.sql`). `v_lk_tercero` excluye NIT/teléfono/email a propósito y `v_cartera` está
negada justamente porque expone el NIT. Que esta vista vaya en un `GRANT` aparte, y no dentro del
bloque de lookups, es para que la próxima ampliación se piense con eso delante.

### 15.1 Contrato

| Columna | Tipo | Qué es |
|---|---|---|
| `tercero_id` | bigint | el id de Odoo; une con `v_lk_tercero` para nombre, ciudad y tipo de cliente |
| `telefono_clave` | text | **últimos 10 dígitos** del teléfono, sin separadores |
| `terceros_con_este_telefono` | int | cuántos terceros comparten esa llave |

**213.067 filas · 196.549 llaves distintas** (medido 2026-09-29; se mueve con el ETL).

⛔ **NO lleva la cédula (`identificacion`)**, por decisión de William. Con el `tercero_id` ya se une a
`v_lk_tercero`, así que para «quién es cliente» no hace falta. Exponerla sería otra decisión.

### 15.2 Reglas de uso

1. ⛔ **`terceros_con_este_telefono = 1` es el cruce seguro.** El **7,57 % de las llaves** (14.883 de
   196.549) apunta a **más de un tercero**, y hay una con **15**. «Tomar el primero» atribuye la
   identidad equivocada **en silencio**, que es el peor modo de fallar: nada lo delata. Los `> 1` se
   tratan explícitamente (mostrar los candidatos, o no resolver).
   ⚠ **Ese 7,57 % es de LLAVES, no de filas.** En filas son 31.401 de 213.067 = **14,74 %**, porque
   una llave ambigua aporta tantas filas como terceros tenga. Las dos cifras son correctas y miden
   cosas distintas.
2. ⚠ **La normalización vive en la vista y en un solo sitio.** Odoo guarda tanto `3124950102` como
   `+573017321181`; los últimos 10 dígitos son la parte estable. Si cada consumidor normalizara por
   su cuenta, dos que se separen darían un cruce que baja sin que nadie sepa por qué.
3. ⚠⚠ **El cruce va a dar POR DEBAJO del 29 % que la intranet midió contra Odoo, y es lo esperado.**
   El ETL guarda **un solo** teléfono: `_fila_tercero` hace `r.get("phone") or r.get("mobile")`, así
   que con los dos poblados se queda con `phone` y descarta el celular. Medido en Odoo: `mobile` solo
   está en 5.591 de 215.382 (**2,6 %**) y el celular real vive en `phone` ⇒ pérdida ≈ **3.340
   terceros (1,5 %)**. Más el 0,5 % del filtro estricto. ⛔ Si diera **mucho** menos, hay que
   investigar antes de dar la cifra por buena — no aceptarla porque «ya cruza».

### 15.3 El filtro, que no es un detalle

La petición original proponía `length(digitos) >= 10`. Ese filtro **fabrica llaves**: sobre
`'3218200 EXT 8530'`, `right(...,10)` devuelve `2182008530`, que tiene forma de celular y no es
ningún teléfono. Medido el 2026-09-29, el laxo se queda con 214.136 y el estricto con **213.067**:

| largo | registros | qué son |
|---:|---:|---|
| 10 | 188.085 | ✔ celular nacional (187.461 empiezan por 3) |
| 12 con `57` | 24.979 | ✔ el mismo, con indicativo |
| **11** | **480** | ⛔ extensiones (`3218200 EXT 8530`), EE.UU. (`+1 860-574-7812`), un dígito de más |
| **20** | **411** | ⛔ **dos números concatenados** en un campo |
| 12 sin `57` | 62 | ⛔ extranjeros |
| 13-30 | 116 | ⛔ variantes de lo mismo |

⇒ el filtro estricto evita **1.069 llaves fabricadas (0,50 %)**.
⚠ **No confundirlos con los 997 terceros de menos de 10 dígitos**: esos los descarta cualquier
filtro, el laxo también, y no son mérito de este. La vista deja fuera 2.072 = 1.069 + 997.

### 15.4 Lo que se decidió NO hacer

- **No se hashea el teléfono.** Se consideró para que la intranet no reciba un directorio de ~196 k
  números. **No sirve**: el espacio de un móvil de 10 dígitos se enumera en segundos, así que un hash
  sin secreto compartido es complejidad sin protección. La mitigación real es el alcance del `GRANT`.
- **No se despliega `agente_ro`.** `sql/marts/20_agente.sql` diseña el patrón correcto para
  consumidores tipo agente (rol propio + whitelist de identidades + log de auditoría de cada
  consulta), pero ⚠ **ese rol NO existe en la base**: el archivo nunca se aplicó. Aquí `intranet_ro`
  es el rol correcto porque el consumidor es **el cron de la propia intranet** — por lotes, sin LLM.
  ⛔ **Si el consumidor pasa a ser un bot conversacional** —que lee texto escrito por desconocidos y
  responde a desconocidos— **esta decisión se revisa**: ahí sí entran la inyección de prompt y la
  exfiltración, y el patrón del `20_agente.sql` es el que corresponde.

### 15.5 Operación

`sql/marts/38_tercero_contacto.sql`, idempotente (`CREATE OR REPLACE VIEW`).
⚠ **Re-ejecutar `24_rol_intranet.sql` DESPUÉS** (allí vive el `GRANT`).
⚠ **No materializa nada**: no entra en `refrescar_mv_dashboards.py` ni toca `bi_mv_refresh`. Se
mantiene al día sola, porque lee `dim_tercero`, que el ETL refresca en cada tick.

## Inventario por lote (`40_inventario_lotes.sql`, 2026-12-03)

La hoja de Inventario de la intranet gana una pestaña por lote. Lo que publica este repo:

- **`marts.dim_lote`**: nombre del lote (`stock.lot.name`), producto, empresa, `creado_en` y
  `fecha_vencimiento`. Se carga en cada tick dentro de `cargar_inventario` (`cargar_lotes`),
  con UPSERT y sin borrar. Negada a `intranet_ro`.
- **`fact_inventario_dia.fecha_ingreso`**: `stock.quant.in_date` como día de Bogotá (la más
  antigua de los quants de la misma clave). NULL en los días anteriores al 2026-12-03.
- **`marts.v_inventario_lote`**: la foto vigente por producto x ubicación x lote. Mismas filas
  y misma suma que `v_inventario_actual`. Concedida a `intranet_ro` en `24_rol_intranet.sql`.

Lo que hay que saber:

- **La fecha de vencimiento no existe hoy en Odoo.** El módulo `product_expiry` está sin
  instalar y `stock.lot` no tiene `expiration_date`; `ref`, `note` y `lot_properties` están
  vacíos. `cargar_lotes` pregunta con `fields_get` y lee el campo solo si existe, así que el
  día que se instale el módulo y se digiten las fechas la columna se llena sin tocar código.
  No se deduce del nombre del lote.
- **`fecha_ingreso = 2026-07-08` no es un ingreso real**: es el día en que se dieron de alta
  los lotes en Odoo. Medido el 2026-12-03 en producto terminado: 110 lotes y 260.645 unidades.
- **`creado_en` no es la fecha de fabricación**: es el alta del registro del lote.
- Aplicar el DDL: el archivo 40 y el `GRANT SELECT ON marts.v_inventario_lote TO intranet_ro`
  van en la misma transacción. Aplicado en producción el 2026-12-03.
- Tests en memoria: `python -m unittest tests.test_inventario_lotes`.
