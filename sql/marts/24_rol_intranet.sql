-- ============================================================================
-- Rol de SOLO LECTURA para los dashboards de la INTRANET + vistas de consulta.
-- Archivo: sql/marts/24_rol_intranet.sql  (ejecutar DESPUÉS de 23). Idempotente.
--
-- Espejo de 20_agente.sql: el consumidor externo NO recibe acceso al hecho
-- (`fact_movimiento_contable`) ni a las dimensiones crudas; solo a una whitelist
-- de objetos pensados para él. Defensa en profundidad: si mañana alguien inyecta
-- SQL en un endpoint de la intranet, lo máximo que puede leer es esto.
--
-- ── ¿POR QUÉ VISTAS DE LOOKUP EN VEZ DE LAS DIMENSIONES? ─────────────────────
-- Los desgloses de los tableros necesitan el NOMBRE del cliente/producto/
-- vendedor, no toda la dimensión. `dim_tercero` tiene ~207k filas con
-- identificación (NIT), teléfono y email: datos personales que un tablero de
-- ventas no necesita. Se exponen vistas recortadas con solo lo descriptivo.
--
-- ── CONTRASEÑA (NO va en el repo) ────────────────────────────────────────────
-- Este script crea el rol SIN contraseña. Asignarla fuera de aquí:
--     ALTER ROLE intranet_ro PASSWORD '<generada>';
-- y luego ponerla en la variable MARTS_DATABASE_URL del servicio de la intranet
-- en Railway:
--     postgresql://intranet_ro:<pass>@<host>:<puerto>/railway
-- ============================================================================


-- ════════════════════════════════════════════════════════════════════════════
-- Vistas de lookup: solo columnas descriptivas, sin datos personales.
-- ════════════════════════════════════════════════════════════════════════════

-- ⚠ Con `CREATE OR REPLACE VIEW` las columnas nuevas se AÑADEN AL FINAL: se pueden
-- agregar al final pero **no quitar ni reordenar** — insertar una en medio hace
-- fallar la re-ejecución con «cannot change name of view column», y este archivo se
-- re-ejecuta cada vez que se reconstruyen las MV. Para QUITAR una columna hay que
-- hacer DROP + CREATE, como en `v_lk_producto` más abajo.
CREATE OR REPLACE VIEW marts.v_lk_tercero AS
SELECT t.tercero_id,
       t.nombre,
       t.tipo_cliente,
       t.ciudad,
       t.departamento,
       t.pais,
       t.cliente_padre,
       -- Zona comercial por departamento (fase 2 de la hoja de Ventas).
       -- ⚠ `map_zona` es la ZONIFICACIÓN DEL CANAL MAYORISTA: sus 37 filas son
       -- todas de MAYORISTA NV. Pero el mapeo es departamento → zona, así que aquí
       -- queda poblada para CUALQUIER cliente con departamento colombiano (~97,8 %
       -- de los terceros; el resto no tiene departamento). Dentro del mayorista cubre el
       -- 100 % del valor —las 4 zonas suman exactamente su total—; usarla en otro
       -- canal es legítimo como corte geográfico, pero es la zonificación del
       -- mayorista, no una regional propia de ese canal.
       -- Los departamentos extranjeros (California/US, Guayas/EC, Lima/PE,
       -- Distrito Nacional/DO) están mapeados a la etiqueta literal 'sin zona';
       -- NULL es «departamento sin mapear o vacío».
       --
       -- No se usa `map_zona_cundinamarca`: ese mapeo parte Cundinamarca en BOGOTA
       -- NORTE / BOGOTA SUR, una sub-zona más fina que las 4 del informe, y
       -- `map_zona` ya resuelve Cundinamarca → CENTRO. Mezclarlos duplicaría filas.
       --
       -- El JOIN no multiplica: se verificó que ningún departamento tiene dos zonas.
       mz.zona                                                  AS zona
FROM marts.dim_tercero t
LEFT JOIN marts.map_zona mz
       ON btrim(upper(mz.departamento)) = btrim(upper(t.departamento))
      AND btrim(upper(mz.categoria))    = 'MAYORISTA NV';

COMMENT ON VIEW marts.v_lk_tercero IS
  'Lookup de clientes para los tableros: solo lo descriptivo. Excluye a '
  'propósito identificacion (NIT), telefono, email y etiqueta. `zona` es la '
  'zonificación del canal MAYORISTA NV aplicada al departamento del cliente.';

-- ⚠ DROP + CREATE y no `CREATE OR REPLACE`: esta vista **perdió** la columna
-- `linea_categoria` (2026-07-30) y `CREATE OR REPLACE VIEW` puede añadir columnas al
-- final pero **no quitarlas** — fallaría con «cannot drop columns from view». Va sin
-- CASCADE a propósito: si algún día alguien crea algo que dependa de este lookup,
-- preferimos que el script falle a que se lo lleve por delante en silencio.
DROP VIEW IF EXISTS marts.v_lk_producto;

CREATE VIEW marts.v_lk_producto AS
SELECT p.producto_id,
       p.codigo,
       p.nombre,
       p.nombre_comercial,
       COALESCE(NULLIF(btrim(p.nombre_comercial), ''), p.nombre) AS etiqueta,
       p.categoria,
       p.es_kit,
       -- ── LÍNEA COMERCIAL: sale del ÁRBOL DE CATEGORÍAS DE ODOO ──────────────
       -- Decisión de William (2026-07-30): la fuente de verdad es Odoo, no un Excel.
       -- Y al medirlo, además de ser la fuente correcta es objetivamente mejor:
       --
       --                            bi_lineas (Excel)   dim_producto.categoria (Odoo)
       --   cobertura del valor .....     94,43 %              100,000 %  (2024/25/26)
       --   productos sin línea .....       5                     0
       --
       -- Los 5 que el Excel no tenía sí están en Odoo: PCN32/33/36 en «Línea Control
       -- Caspa» —una línea entera que al Excel le falta— y PCN34/35 en «Anti Caída».
       -- Las cifras coinciden: Reparación da 31.410.481.087 en 2025 contra los
       -- 31.410.435.978 que daba TRADICIONAL en el Excel.
       --
       -- ⚠ **NO volver a `bi_lineas`.** Su única ventaja aparente es tener 12 líneas
       -- en vez de 10, pero eso es porque parte «Especializada» en BITE ME +
       -- LANZAMIENTO + BOOSTER + PERFUME (verificado: suman lo mismo, 4.433 mill.).
       -- A cambio deja el 5,6 % del negocio sin clasificar.
       --
       -- La normalización quita el prefijo del árbol y luego el «Línea »/«Linea »
       -- inicial, porque el árbol de Odoo es inconsistente: unos nodos lo llevan y
       -- otros no («Pocion Plus», «Sport», «Anti Caída»), y «Linea Especializada» va
       -- sin acento. Resultado: Reparación · Tongole · Pocion Plus · Anti Caída ·
       -- Especializada · B8 · Kids · Facial · Sport · Control Caspa (+ Kits, Sachet,
       -- Accesorios y Add On's, que son formatos y no líneas, pero son nodos reales
       -- del mismo nivel y se muestran tal cual en vez de esconderlos).
       -- Verificado: ningún par de nodos colisiona en la misma etiqueta.
       --
       -- El `( Importado)?` cubre «Inventario/Producto Terminado Importado/…», que hoy
       -- tiene 2 productos sin ventas: sin él, el día que se vendan caerían en
       -- «(sin línea)» y parecería un hueco de datos.
       --
       -- NULL = el producto no es producto terminado (materia prima, empaques,
       -- gastos…). Es lo correcto: esos no tienen línea comercial.
       CASE WHEN p.categoria ~ '^Inventario/Producto Terminado( Importado)?/' THEN
           NULLIF(
             regexp_replace(
               regexp_replace(btrim(p.categoria),
                              '^Inventario/Producto Terminado( Importado)?/', ''),
               '^L[ií]nea\s+', '', 'i'),
             '')
       END                                                      AS linea,
       -- ── IDENTIFICADOR EXTERNO (ver sql/marts/33_producto_identificadores.sql) ──
       -- El código con el que el producto se conoce FUERA de la casa. Se expone porque es
       -- lo que permite cruzar con fuentes externas: medido 2026-08-06, el UPC de Nielsen
       -- ES este código (18 de 18). ⚠ NULL en los 39 kits (no llevan EAN registrado) y en
       -- 10 productos sueltos. `ean_valido` separa los EAN reales de los placeholder.
       p.codigo_barras,
       p.ean_valido
FROM marts.dim_producto p;

COMMENT ON VIEW marts.v_lk_producto IS
  'Lookup de productos para los tableros. `etiqueta` = nombre_comercial si '
  'existe, si no el nombre técnico (es lo que se muestra en los gráficos). '
  '`linea` sale del arbol de categorias de ODOO (100 % de cobertura del valor); '
  'NO de bi_lineas. La categoria de producto (SHAMPOO/MASCARILLA/...) NO existe '
  'en Odoo y por eso ya no se expone. `codigo_barras` es el EAN: el identificador '
  'para cruzar con Nielsen y con los retailers.';

CREATE OR REPLACE VIEW marts.v_lk_vendedor AS
SELECT v.vendedor_id, v.nombre
FROM marts.dim_vendedor v;

CREATE OR REPLACE VIEW marts.v_lk_empresa AS
SELECT e.empresa_id, e.nombre
FROM marts.dim_empresa e;


-- ════════════════════════════════════════════════════════════════════════════
-- Rol de solo lectura.
-- ════════════════════════════════════════════════════════════════════════════
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'intranet_ro') THEN
        CREATE ROLE intranet_ro LOGIN;
    END IF;
END $$;

-- Sin acceso por defecto a nada; se concede SOLO lo necesario.
GRANT USAGE ON SCHEMA marts TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Ventas — fase 1).
GRANT SELECT ON
    marts.mv_ventas_dia,
    marts.mv_ventas_mes,
    marts.mv_ventas_kpi_mes,
    marts.mv_presupuesto_mes,
    marts.mv_ventas_presupuesto_mes,  -- ventas vs presupuesto por mes × categoría
    -- DEVOLUCIONES (notas crédito) por empresa × mes × canal. DDL en
    -- 37_devoluciones_dashboards.sql ⇒ RE-EJECUTAR este archivo después del 37.
    -- ⚠⚠ Es INFORMATIVA: `venta` en mv_ventas_mes YA es neta de devoluciones, así que
    -- restarle estas cifras cuenta el mismo dinero dos veces. Antes del 2026-09-08 no
    -- había NINGÚN objeto con devoluciones concedido al rol, y por eso la intranet y el
    -- MCP no podían responder nada sobre el tema: faltaba la fuente, no el prompt.
    marts.mv_ventas_devoluciones_mes
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Contabilidad — fase 2).
-- DDL en 26_contabilidad_dashboards.sql ⇒ este archivo (24) hay que RE-EJECUTARLO
-- después del 26, aunque numéricamente vaya antes. Mismo caso que ya ocurre con 23.
-- Se conceden solo las AGREGACIONES: el hecho contable (4,37 M de líneas, con el
-- detalle de cada asiento) y `dim_cuenta` siguen fuera del alcance del rol.
GRANT SELECT ON
    marts.mv_contab_cuenta_mes,       -- movimiento por empresa × mes × cuenta
    marts.mv_contab_detalle_mes,      -- detalle por cuenta × tercero × categoría × país × línea
    marts.mv_balance_mes,             -- estado de situación financiera (densa)
    marts.mv_pyg_mes,                 -- estado de resultados (grano N4)
    marts.mv_flujo_mes,               -- flujo de efectivo (renglones agregables)
    marts.mv_contab_tercero_mes,      -- comportamiento de clientes/proveedores
    marts.mv_contab_centro_mes,       -- comportamiento por centro de costo
    marts.mv_contab_canal_mes         -- comportamiento por canal
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Ventas — fase 2).
-- DDL en 27_ventas_dashboards_fase2.sql ⇒ mismo caso que 23 y 26: re-ejecutar ESTE
-- archivo después del 27.
GRANT SELECT ON
    marts.mv_ventas_kit_mes,          -- unidades y valor a nivel de KIT
    marts.mv_ventas_cliente_primera,  -- primera/última compra por cliente
    marts.mv_ventas_recompra          -- tasa de recompra por nivel
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Nielsen — panel de mercado).
-- DDL en 28_nielsen_dashboards.sql ⇒ re-ejecutar ESTE archivo después del 28.
-- ⚠ `bi_nielsen` CRUDO sigue negado: la intranet solo ve las dos MV tipadas.
GRANT SELECT ON
    marts.mv_nielsen_semana,          -- agregada: share, ranking y series
    marts.mv_nielsen_item_semana      -- detalle por item: ranking de productos y dist_num
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Cuentas clave — sell-in vs sell-out).
-- DDL en 29_cuentas_clave_dashboards.sql ⇒ re-ejecutar ESTE archivo después del 29.
-- ⚠ Los TRES volcados crudos siguen negados (`bi_cuentas_clave`,
-- `bi_cuentas_clave_ventas`, `bi_inventario_cclave`, `bi_tiendas_cclave`): la
-- intranet solo ve las MV tipadas, que además ya resuelven los empalmes a
-- `tercero_id` y `producto_id` — y que a propósito NO exponen la columna `valores`,
-- porque viene vacía en los 10 retailers.
GRANT SELECT ON
    marts.mv_cclave_venta_mes,        -- sell-out: cliente x mes x producto x tienda
    marts.mv_cclave_inventario,       -- inventario en tienda (una FOTO, no serie)
    marts.mv_cclave_tienda            -- catalogo de tiendas: denominador de cobertura
TO intranet_ro;

-- Vista materializada de dashboards (hoja Cartera — saldos, mora y responsable).
-- DDL en 30_cartera_dashboards.sql ⇒ re-ejecutar ESTE archivo después del 30.
-- ⚠⚠ `v_cartera` sigue NEGADA y no es negociable: expone `identificacion`, o sea el
-- NIT del tercero. La MV no lo propaga, y por eso es ella la que se concede.
-- ⚠ `bi_cartera` (el volcado del pipeline viejo) también sigue negado: es un CSV
-- manual con todas las columnas en VARCHAR y un `responsable` que ya está resuelto
-- dentro de la MV.
GRANT SELECT ON
    marts.mv_cartera_saldo            -- cartera por linea de CxC, sin NIT
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Marketing — meta del mes, ROAS y embudo).
-- DDL en 31_marketing_dashboards.sql ⇒ re-ejecutar ESTE archivo después del 31.
-- ⚠ Se conceden las MV y NO las tablas de aterrizaje `bi_marketing_*_dia`: el gasto
-- de la MV ya viene convertido a la moneda del país con la TRM vigente de cada día,
-- y el aterrizaje está en la moneda de la CUENTA — que en Ecuador es COP aunque el
-- país reporte en USD. Leer el aterrizaje directamente daría un ROAS ~4.000 veces
-- mayor sin que nada lo delatara.
GRANT SELECT ON
    marts.mv_marketing_gasto_dia,     -- gasto x plataforma, ya convertido (+ trm_usada)
    marts.mv_marketing_web_dia,       -- venta, pedidos, sesiones e impresiones
    marts.mv_marketing_atribucion_dia -- venta atribuida por canal
TO intranet_ro;

-- Semillas que la intranet necesita para armar los estados: el catálogo y el orden
-- de los renglones derivados, y la tasa de renta por empresa. Van en la base y no
-- en el código de la intranet para que no se dupliquen ni deriven.
GRANT SELECT ON
    marts.bi_pyg_renglon,
    marts.bi_tasa_renta,
    marts.bi_producto_lanzamiento,    -- fecha de lanzamiento (dato de negocio)
    marts.bi_ciclo_vida,              -- tramos de ciclo de vida y meta de crecimiento
    marts.bi_nielsen_market,          -- metadatos de los universos (cual es el total)
    marts.bi_nielsen_marca_propia,    -- marcas de la casa dentro del panel
    marts.bi_cclave_cliente,          -- retailer -> tercero_id (verificado, ver 29_*)
    marts.bi_cclave_ciclo,            -- dias de reposicion por retailer (nace VACIA)
    marts.bi_cartera_tipo_credito,    -- que tipos son cartera de credito, y por que no
                                      -- lo son los demas (la hoja publica el motivo)
    marts.bi_marketing_pais,          -- paises del tracker: moneda, zona horaria, orden
    marts.bi_marketing_cuenta         -- QUE PLATAFORMAS tiene cada pais. La intranet la
                                      -- lee para no ofrecer TikTok en Rep. Dominicana,
                                      -- que no lo tiene: la ausencia de fila ES el dato
TO intranet_ro;

-- Vistas materializadas de dashboards (hoja Compras — valor, proveedores, productos y OC).
-- DDL en 35_compras_dashboards.sql ⇒ re-ejecutar ESTE archivo después del 35.
-- ⚠ `v_compras_producto` y `v_compras_bi` siguen NEGADAS: exponen cuenta contable, centro de costo
-- y el detalle línea a línea de cada factura de proveedor. Un tablero necesita los agregados.
-- ⚠ `dim_orden_compra` cruda también: su `monto_*` viene en la MONEDA DE LA OC, y sumarlo mezclaría
-- pesos con dólares. La MV publica `contabilizado_subtotal`, que sale del hecho y está en COP.
GRANT SELECT ON
    marts.mv_compras_mes,             -- valor y cantidad por mes x proveedor x producto x categoria
    marts.mv_compras_kpi_mes,         -- conteos DISTINTOS (no aditivos)
    marts.mv_compras_oc,              -- Lead Time y estado de las ordenes de compra
    marts.mv_compras_recompra         -- recompra y frecuencia en 3 ejes (nivel: NO se suman)
TO intranet_ro;

-- Hoja de INVENTARIO (36_inventario.sql) ⇒ re-ejecutar ESTE archivo después del 36.
-- ⚠⚠ Aquí se conceden VISTAS, no vistas materializadas, y es deliberado: la foto de un día
-- son 1.366 filas sobre un índice, así que materializar solo añadiría una ventana en la que el
-- dato mostrado no es el cargado — justo lo que un tablero de frescura no puede permitirse. El
-- razonamiento completo está al final del 36.
-- ⚠ Consecuencia para la intranet: al no haber MV, estas vistas NO aparecen en `bi_mv_refresh`,
-- así que la hoja usa su propia versión de datos (`MAX(_loaded_at)`), como `pagos_db.py`.
-- ⚠ `fact_inventario_dia` crudo queda NEGADO: la vista ya resuelve nombres y acota al último día,
-- y conceder el hecho invitaría a sumar entre fechas — sus medidas son SEMI-ADITIVAS y sumar dos
-- días da el doble del inventario, no la existencia de dos días.
-- ⚠ `dim_ubicacion` cruda también: expone las ubicaciones de proveedor y de maquilador, que son
-- terceros. La vista publica solo las internas, ya agregadas con su almacén.
GRANT SELECT ON
    marts.v_inventario_actual,        -- la foto vigente: existencias por producto x ubicacion
    marts.v_inventario_movimiento_hoy -- que entro y que salio, con el usage de las dos puntas
TO intranet_ro;

-- Inventario POR LOTE (40_inventario_lotes.sql) ⇒ re-ejecutar ESTE archivo después del 40.
-- ⚠ `dim_lote` cruda queda NEGADA, como `dim_ubicacion`: la vista ya la resuelve y la acota a
-- lo que tiene existencia interna hoy.
GRANT SELECT ON
    marts.v_inventario_lote           -- la foto por producto x ubicacion x lote, con sus fechas
TO intranet_ro;

-- Bitácora de refresco: la intranet la lee para invalidar su caché y mostrar
-- "datos actualizados hace X". Solo SELECT (la escribe el ETL con su rol).
GRANT SELECT ON marts.bi_mv_refresh TO intranet_ro;

-- Lookups descriptivos.
GRANT SELECT ON
    marts.v_lk_tercero,
    marts.v_lk_producto,
    marts.v_lk_vendedor,
    marts.v_lk_empresa,
    marts.v_lk_cuenta        -- PUC + clasificación derivada (26_*.sql)
TO intranet_ro;

-- ⚠⚠ CONTACTO — EL PRIMER OBJETO CON DATO PERSONAL AL ALCANCE DE ESTE ROL.
-- Antes de esta línea `intranet_ro` no llegaba a NI UNA columna de PII: ni cédula, ni teléfono, ni
-- correo (medido 2026-09-28 sobre los 44 GRANT). Va aparte de los lookups de arriba, y no dentro,
-- justo para que se vea.
-- El caso: el cargador de conversaciones de WhatsApp de la intranet necesita saber quién de los que
-- escribe ya es cliente. La alternativa que pedían era **credenciales de Odoo** —el ERP entero, con
-- escritura—, así que esta vista de DOS columnas es estrictamente menos de lo que se iba a dar.
-- ⛔ NO lleva la cédula (`identificacion`): con el `tercero_id` ya se une a `v_lk_tercero`, que trae
-- nombre, ciudad y tipo de cliente. Exponerla sería otra decisión, con otro dueño.
-- ⚠ `dim_tercero` sigue NEGADA: la vista accede a ella con los privilegios de su DUEÑO (ver la nota
-- de abajo), así que el rol no alcanza el correo ni el NIT que la tabla sí tiene.
-- ⛔ Si el consumidor deja de ser el cron y pasa a ser un bot conversacional, esto se revisa: el
-- patrón para eso es el de `20_agente.sql` (rol propio + whitelist + log de auditoría).
GRANT SELECT ON marts.v_lk_tercero_contacto TO intranet_ro;  -- 38_tercero_contacto.sql

-- ⚠⚠ DIRECCIÓN — EL SEGUNDO OBJETO CON DATO PERSONAL AL ALCANCE DE ESTE ROL (2026-10-10).
-- Para los mapas de clientes de la intranet: la dirección de los clientes LISTABLES (NIT o canal
-- mayorista/distribuidor). La regla vive en `39_tercero_geo.sql` (`v_tercero_geo_base`, que NO se
-- concede): a las personas naturales la vista les deja nombre y calle en NULL, así que por aquí
-- solo sale la ciudad y el departamento de un consumidor, que `v_lk_tercero` ya publicaba.
-- ⛔ Ni NIT, ni teléfono, ni correo.
-- ⚠ El consumidor SÍ es conversacional (el conector MCP de la intranet), que es justo el caso que
-- el aviso de arriba pide revisar. Lo que lo cubre está en la intranet y no en un rol propio: cada
-- consulta va con la identidad de un EMPLEADO autenticado, la hoja `clientes-geo` nace inactiva y
-- se concede por persona o por rol (whitelist), y el conector deja auditoría de cada llamada. Y lo
-- que se expone son negocios, no consumidores. Si algún día lo consume un bot que hable con
-- desconocidos, esto se revisa.
-- ⚠ Re-ejecutar este archivo DESPUÉS del 39: si no, falla al conceder sobre objetos que no existen.
GRANT SELECT ON marts.v_lk_tercero_geo TO intranet_ro;        -- 39_tercero_geo.sql
-- La MV del mapa: agregable por zona, sin nombre ni calle (ver la cabecera del 39).
GRANT SELECT ON marts.mv_clientes_geo_mes TO intranet_ro;     -- 39_tercero_geo.sql

-- En PostgreSQL una VISTA accede a sus tablas base con los privilegios de su
-- DUEÑO, no de quien consulta (salvo que se cree con `security_invoker = true`,
-- PG15+). Por eso basta el GRANT sobre la vista: NO hace falta —ni se debe—
-- conceder SELECT sobre marts.dim_tercero, y el rol sigue sin poder leer las
-- columnas que la vista no expone.
-- ⚠ Las MATERIALIZED VIEWS son tablas físicas: el GRANT de arriba es directo y
-- suficiente, y no arrastra acceso a v_ventas_bi ni al hecho contable.

-- Cinturón de seguridad: revocar cualquier privilegio de escritura heredado de
-- PUBLIC y asegurar que no puede crear objetos en el esquema.
REVOKE CREATE ON SCHEMA marts FROM intranet_ro;

-- NOTA: NO se concede SELECT sobre marts.fact_movimiento_contable, dim_cuenta,
-- dim_tercero, dim_producto, v_ventas_bi, v_ventas_explotada, v_ventas_producto,
-- v_cartera ni las bi_* CRUDAS (bi_nielsen, bi_lineas, bi_presupuesto,
-- bi_cuentas_clave*, bi_cartera, bi_cliente_credito…). Nielsen (28_*), cuentas
-- clave (29_*) y cartera (30_*) conceden solo sus MV, nunca las tablas base.
-- ⚠ En cartera el motivo es más fuerte que en las otras: `v_cartera` expone el NIT.
--
-- ⚠ Las `bi_*` que SÍ se conceden son SEMILLAS CURADAS, no volcados de Excel:
-- bi_pyg_renglon, bi_tasa_renta, bi_producto_lanzamiento, bi_ciclo_vida,
-- bi_nielsen_market, bi_nielsen_marca_propia, bi_cclave_ciclo y bi_mv_refresh. Son
-- catálogos pequeños que la intranet necesita para armar sus estados y que no
-- tendría sentido duplicar en código Python.
--
-- ⚠ `bi_cclave_ciclo` nace VACÍA y se concede igual, a propósito: la intranet
-- necesita poder leerla para saber que está vacía y decir «no calculable» con la
-- razón. Si no se concediera, el mismo caso llegaría como un 503 de tablero caído.
--
-- ⚠ `bi_lineas` ya NO se usa para nada (2026-07-30). El ETL la sigue cargando y el
-- .pbix la sigue leyendo, pero ningún objeto concedido a la intranet la mira: la
-- línea comercial sale del árbol de categorías de Odoo. Ver el comentario largo en
-- `v_lk_producto` antes de volver a engancharla «porque tiene más líneas».
--
-- ⚠ La hoja de contabilidad NO fue una excepción a eso: se concedieron sus siete MV
-- agregadas y `v_lk_cuenta`, pero el hecho contable y `dim_cuenta` siguen negados.
-- Un tablero necesita totales por mes, no el detalle de cada asiento.
--
-- ⚠ MARKETING (31_*) niega tres cosas, y las tres por el mismo motivo — que el dato
-- crudo se lee mal:
--   · `bi_marketing_gasto_dia` / `_web_dia` / `_atribucion_dia` (el aterrizaje) están
--     en la moneda de la CUENTA, no la del país. Las cuentas de Meta y Google de
--     Ecuador facturan en COP mientras Ecuador reporta en USD: leer el aterrizaje
--     directamente daría un ROAS ~4.000 veces mayor y parecería correcto. La MV es la
--     que convierte, con la TRM vigente de cada día, y publica `trm_usada`.
--   · `bi_trm_dia` es insumo de ese cálculo, no dato de la hoja. La intranet no la
--     necesita para nada y concederla solo invitaría a re-convertir por su cuenta.
