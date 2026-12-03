-- ============================================================================
-- 40_inventario_lotes.sql — el inventario POR LOTE: el nombre del lote, su fecha de ingreso
-- y su fecha de vencimiento. Idempotente. Va DESPUÉS de 36_inventario.sql.
--
-- ⚠ Re-conceder después: el GRANT de `v_inventario_lote` está en `24_rol_intranet.sql`. Al
-- aplicar este archivo, el GRANT va EN LA MISMA TRANSACCIÓN (el DROP VIEW se lo lleva).
--
-- ── LO MEDIDO CONTRA ODOO (2026-12-03, producción) ──────────────────────────────────
--   quants internos ................ 2.663, con 955 lotes distintos
--   producto terminado ............. 1.839 quants, 1.578 con lote
--                                    1.624.688 de 1.802.113 uds positivas llevan lote (90 %)
--                                    59 referencias con tracking=lot, 36 sin seguimiento
--   materia prima .................. 200 de 244 quants con lote
--   empaque ........................ 34 de 502 quants con lote
--
-- ── ⚠⚠ LA FECHA DE VENCIMIENTO NO EXISTE HOY EN ODOO ────────────────────────────────
-- El módulo `product_expiry` está SIN INSTALAR (`ir.module.module.state = uninstalled`), así
-- que `stock.lot` NO tiene `expiration_date`, `use_date`, `removal_date` ni `alert_date`. Y
-- no está anotada en otro sitio: `ref`, `note` y `lot_properties` están vacíos en los 742
-- lotes de producto terminado con existencia.
--
-- Por eso `dim_lote.fecha_vencimiento` nace NULL en todas las filas, y es correcto: el ETL
-- lee `expiration_date` SOLO SI EL CAMPO EXISTE (lo pregunta con `fields_get`). El día que se
-- instale el módulo y se digiten las fechas, la columna se llena sola, sin tocar código.
--
-- ⚠ NO se deduce del nombre del lote. Los nombres tienen pinta de llevar año y mes
-- (`26071228`, `512-26`), pero conviven al menos seis formatos (`PCN32LOT`, `A289128`,
-- `470-26T2`…) y ninguno está documentado: una fecha deducida sería una fecha inventada con
-- aspecto de dato, y en vencimientos eso es peor que un hueco.
--
-- ── LA FECHA DE INGRESO SÍ EXISTE ───────────────────────────────────────────────────
-- `stock.quant.in_date` está ALMACENADO y poblado en el 100 % de los quants con lote. Odoo lo
-- conserva al mover el lote entre ubicaciones internas, así que es «cuándo entró este lote»,
-- no «cuándo llegó a esta estantería». Se guarda como DÍA DE BOGOTÁ (Odoo lo tiene en UTC).
-- ============================================================================

-- ── dim_lote ─────────────────────────────────────────────────────────────────
-- ⚠ El nombre del lote NO es único: medido, 14 de 937 nombres se repiten entre productos.
-- Dentro de un mismo producto sí lo es (0 repetidos). Se agrupa por `lote_id`, nunca por nombre.
-- ⚠ Se carga con UPSERT y SIN borrar: `fact_inventario_dia` guarda historia, y un lote que
-- hoy ya no tiene existencia sigue haciendo falta para rotular los días pasados.
CREATE TABLE IF NOT EXISTS marts.dim_lote (
    lote_id           BIGINT PRIMARY KEY,    -- stock.lot id
    nombre            TEXT,                  -- name (Lot/Serial Number)
    producto_id       BIGINT,
    empresa_id        BIGINT,
    creado_en         DATE,                  -- create_date del lote EN ODOO, día de Bogotá.
                                             -- ⚠ NO es la fecha de fabricación: es cuándo se
                                             -- dio de alta el registro (medido: los primeros
                                             -- 2026-07-08, el día que se cargaron en bloque).
    fecha_vencimiento DATE,                  -- expiration_date. NULL mientras Odoo no lo tenga.
    _loaded_at        TIMESTAMP DEFAULT (now() AT TIME ZONE 'America/Bogota')
);

CREATE INDEX IF NOT EXISTS ix_dim_lote_producto ON marts.dim_lote (producto_id);

COMMENT ON TABLE marts.dim_lote IS
  'Lotes de Odoo (stock.lot) que tienen o tuvieron existencia interna. fecha_vencimiento es '
  'NULL mientras el modulo product_expiry no este instalado en Odoo: NO se deduce del nombre. '
  'creado_en es el alta del registro, no la fabricacion.';

-- ── la fecha de ingreso, en el hecho ─────────────────────────────────────────
-- Va en el hecho y no en `dim_lote` porque es del QUANT: el mismo lote puede haber entrado
-- en dos ubicaciones en días distintos. Al agregar varios quants de la misma PK, el ETL
-- guarda la MÁS ANTIGUA. Los días anteriores a este cambio quedan en NULL: no se inventa.
ALTER TABLE marts.fact_inventario_dia ADD COLUMN IF NOT EXISTS fecha_ingreso DATE;

-- ── v_inventario_lote ────────────────────────────────────────────────────────
-- La foto vigente al grano producto × ubicación × lote, con el lote ROTULADO y sus fechas.
-- Mismas filas y misma suma que `v_inventario_actual` (misma tabla, mismo último día): el
-- lote solo añade columnas, así que el total por lote tiene que cuadrar con el del tablero.
--
-- ⚠ Vista NUEVA en vez de añadir columnas a `v_inventario_actual`: aquella la lee el tablero
-- en producción cada pocos segundos, y recrearla (DROP … CASCADE) abre una ventana sin GRANT.
--
-- ⚠ Las filas SIN lote (`lote_id = -1`) NO se excluyen: son existencia real de referencias sin
-- seguimiento por lote, y quitarlas haría que la hoja por lote no sume el inventario.
DROP VIEW IF EXISTS marts.v_inventario_lote;

CREATE VIEW marts.v_inventario_lote AS
WITH ultimo AS (
    SELECT MAX(fecha_key) AS fecha_key FROM marts.fact_inventario_dia
)
SELECT f.fecha_key,
       f.producto_id,
       f.ubicacion_id,
       f.lote_id,
       (f.lote_id <> -1)                                            AS tiene_lote,
       CASE WHEN f.lote_id = -1 THEN '(sin lote)'
            -- Un lote que el hecho conoce y la dimensión todavía no: se dice, no se esconde.
            ELSE COALESCE(NULLIF(btrim(l.nombre), ''), '(lote ' || f.lote_id || ')')
       END                                                          AS lote,
       f.fecha_ingreso,
       l.creado_en                                                  AS lote_creado_en,
       l.fecha_vencimiento,
       COALESCE(f.almacen_id, -1)                                   AS almacen_id,
       COALESCE(f.empresa_id, -1)                                   AS empresa_id,
       u.nombre                                                     AS ubicacion,
       COALESCE(u.usage, '(sin usage)')                             AS usage,
       COALESCE(NULLIF(btrim(a.codigo), ''), '(sin almacen)')       AS almacen_codigo,
       COALESCE(NULLIF(btrim(a.nombre), ''), '(sin almacen)')       AS almacen,
       p.codigo                                                     AS producto_codigo,
       COALESCE(NULLIF(btrim(p.nombre_comercial), ''), p.nombre)    AS producto,
       COALESCE(NULLIF(btrim(p.categoria), ''), '(sin categoria)')  AS categoria,
       f.cantidad,
       f.reservada,
       (COALESCE(f.cantidad, 0) - COALESCE(f.reservada, 0))         AS libre,
       f._loaded_at                                                 AS foto_at
FROM marts.fact_inventario_dia f
JOIN ultimo ON ultimo.fecha_key = f.fecha_key
LEFT JOIN marts.dim_lote      l ON l.lote_id      = f.lote_id
LEFT JOIN marts.dim_ubicacion u ON u.ubicacion_id = f.ubicacion_id
LEFT JOIN marts.dim_almacen   a ON a.almacen_id   = f.almacen_id
LEFT JOIN marts.dim_producto  p ON p.producto_id  = f.producto_id;

COMMENT ON VIEW marts.v_inventario_lote IS
  'La foto vigente de existencias por producto x ubicacion x LOTE, con el nombre del lote, '
  'su fecha de ingreso (stock.quant.in_date, dia de Bogota) y su fecha de vencimiento. '
  'Mismas filas y misma suma que v_inventario_actual. fecha_vencimiento es NULL mientras '
  'Odoo no tenga el modulo product_expiry: no se deduce del nombre del lote. Sin dinero.';
