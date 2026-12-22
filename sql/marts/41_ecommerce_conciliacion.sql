-- ============================================================================
-- 41_ecommerce_conciliacion.sql — la réplica de Shopify y de Odoo que lee la CONCILIACIÓN
-- E-COMMERCE de la intranet (`apps/conciliacion`, pendiente 353). Idempotente.
--
-- Cuatro tablas, todas de solo lectura para la intranet (rol `intranet_ro`):
--   bi_shopify_pedido          pedidos de la tienda de Colombia (Admin API GraphQL)
--   bi_shopify_transaccion     sus transacciones de pago (venta, autorización, captura…)
--   bi_ecommerce_pedido_odoo   `sale.order` de la tienda Shopify (conector Emipro `shopify_ept`)
--   bi_ecommerce_factura_odoo  `account.move` de cliente: facturas y notas crédito
-- Las llena `cargar_ecommerce.py`, que `run_dw.py` llama en el tick de cierre.
--
-- ⚠ HISTORIA: estas tablas se crearon y se cargaron A MANO el 2026-12-17 (Sebastián, carga
-- inicial desde el 2025-12-01). Su DDL y su cargador se quedaron en su equipo y nunca llegaron
-- a GitHub, así que este archivo se RECONSTRUYÓ el 2026-12-22 leyendo el catálogo de producción
-- (`information_schema.columns`, `pg_indexes`, `pg_constraint` y los GRANT): mismas columnas,
-- mismos tipos, mismos índices. Aplicarlo sobre producción no cambia nada.
--
-- ⚠ El GRANT va AQUÍ y no en `24_rol_intranet.sql`: ese archivo se puede ejecutar antes que
-- este, y un GRANT sobre una tabla que aún no existe aborta el archivo entero.
--
-- Las llaves del cruce (medidas en la Fase 0, docs/conciliacion-ecommerce-prompt.md de la
-- intranet): `referencia_pago` de la transacción ↔ `payment_id` del pedido de Odoo ↔
-- `referencia_pago_shopify` de la factura; `nombre` del pedido (#188770) ↔ `referencia_cliente`
-- del pedido de Odoo ↔ `referencia` de la factura; `origen` de la factura ↔ `nombre` del pedido
-- de Odoo (S215884).
-- ============================================================================

-- ── Pedidos de Shopify ───────────────────────────────────────────────────────
-- ⚠ Los importes son los de la TIENDA (`shopMoney`) y llevan el impuesto dentro: las tiendas
-- tienen «los precios incluyen impuestos» (`taxesIncluded`). `subtotal` es después de
-- descuentos y sin envío; `total` = subtotal + envío. `total_actual` descuenta reembolsos.
CREATE TABLE IF NOT EXISTS marts.bi_shopify_pedido (
    pedido_id          BIGINT PRIMARY KEY,       -- legacyResourceId del pedido
    tienda             TEXT NOT NULL,            -- código de país de la tienda (hoy solo 'CO')
    nombre             TEXT NOT NULL,            -- name, '#188770'
    creado             TIMESTAMPTZ,              -- createdAt
    procesado          TIMESTAMPTZ,              -- processedAt
    actualizado        TIMESTAMPTZ,              -- updatedAt: la marca de la carga incremental
    cancelado          TIMESTAMPTZ,              -- cancelledAt
    motivo_cancelacion TEXT,                     -- cancelReason
    estado_financiero  TEXT,                     -- displayFinancialStatus (PAID, EXPIRED…)
    origen             TEXT,                     -- sourceName ('web', o el id de la app)
    moneda             TEXT,                     -- currencyCode
    total              NUMERIC,                  -- totalPriceSet
    subtotal           NUMERIC,                  -- subtotalPriceSet
    envio              NUMERIC,                  -- totalShippingPriceSet
    descuentos         NUMERIC,                  -- totalDiscountsSet
    impuestos          NUMERIC,                  -- totalTaxSet
    reembolsado        NUMERIC,                  -- totalRefundedSet
    total_actual       NUMERIC,                  -- currentTotalPriceSet
    pasarelas          TEXT,                     -- paymentGatewayNames, unidas con ' | '
    _loaded_at         TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_bi_shopify_pedido_nombre ON marts.bi_shopify_pedido (nombre);
CREATE INDEX IF NOT EXISTS ix_bi_shopify_pedido_creado ON marts.bi_shopify_pedido (creado);

-- ── Transacciones de Shopify ─────────────────────────────────────────────────
-- ⚠ Un pedido de Addi Marketplace entra como AUTHORIZATION + CAPTURE (la captura lleva
-- `padre_id`), y con OTRA referencia que la venta normal. Los reintentos fallidos de un pago
-- quedan como SALE en FAILURE: un pedido puede tener varias transacciones (medido: hasta 15).
CREATE TABLE IF NOT EXISTS marts.bi_shopify_transaccion (
    transaccion_id  BIGINT PRIMARY KEY,          -- id numérico del gid OrderTransaction
    pedido_id       BIGINT NOT NULL,             -- marts.bi_shopify_pedido.pedido_id
    tipo            TEXT,                        -- kind (SALE, AUTHORIZATION, CAPTURE, REFUND…)
    estado          TEXT,                        -- status (SUCCESS, FAILURE, PENDING…)
    pasarela        TEXT,                        -- formattedGateway
    monto           NUMERIC,                     -- amountSet.shopMoney
    moneda          TEXT,
    referencia_pago TEXT,                        -- paymentId: el external_reference de la pasarela
    autorizacion    TEXT,                        -- authorizationCode
    procesada       TIMESTAMPTZ,                 -- processedAt
    padre_id        BIGINT,                      -- parentTransaction (la captura apunta a su autorización)
    prueba          BOOLEAN,                     -- test
    _loaded_at      TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_bi_shopify_tx_ref ON marts.bi_shopify_transaccion (referencia_pago);
CREATE INDEX IF NOT EXISTS ix_bi_shopify_tx_pedido ON marts.bi_shopify_transaccion (pedido_id);

-- ── Pedidos e-commerce de Odoo (sale.order) ──────────────────────────────────
-- Los que trae el conector de Shopify: con `shopify_instance_id`, o con `client_order_ref`
-- '#…' (5 pedidos de 2026 no tienen instancia y sí la referencia). Todos los estados.
-- ⚠ `estado_facturacion` (invoice_status) NO dice si el pedido está facturado: medido en la
-- Fase 0, 10.848 pedidos en 'to invoice' tienen todos su factura. Facturado = factura publicada
-- y no revertida.
CREATE TABLE IF NOT EXISTS marts.bi_ecommerce_pedido_odoo (
    pedido_odoo_id     INTEGER PRIMARY KEY,      -- sale.order id
    nombre             TEXT,                     -- name, 'S215884'
    shopify_order_id   TEXT,                     -- = bi_shopify_pedido.pedido_id, como texto
    numero_shopify     TEXT,                     -- shopify_order_number, '188770'
    referencia_cliente TEXT,                     -- client_order_ref, '#188770'
    payment_id         TEXT,                     -- referencia de pago que guardó el conector
    pasarela           TEXT,                     -- shopify_payment_gateway_id (nombre)
    instancia_id       INTEGER,                  -- shopify_instance_id
    compania_id        INTEGER,                  -- company_id (1 hasta feb-2026, luego 8)
    estado             TEXT,                     -- state
    estado_facturacion TEXT,                     -- invoice_status (ver el aviso de arriba)
    total              NUMERIC,                  -- amount_total
    fecha_pedido       TIMESTAMP,                -- date_order, UTC como lo guarda Odoo
    write_date         TIMESTAMP,                -- marca de la carga incremental (UTC)
    _loaded_at         TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_bi_ec_pedido_payment ON marts.bi_ecommerce_pedido_odoo (payment_id);
CREATE INDEX IF NOT EXISTS ix_bi_ec_pedido_ref ON marts.bi_ecommerce_pedido_odoo (referencia_cliente);
CREATE INDEX IF NOT EXISTS ix_bi_ec_pedido_nombre ON marts.bi_ecommerce_pedido_odoo (nombre);

-- ── Facturas y notas crédito de cliente de Odoo (account.move) ───────────────
-- TODAS las de cliente (out_invoice / out_refund) desde el 2025-12-01, de e-commerce o no:
-- el cruce las busca por sus llaves y una factura B2B no casa con ninguna. SIN borradores: un
-- borrador sale en la lista de facturas de una partida como si fuera una anulada.
CREATE TABLE IF NOT EXISTS marts.bi_ecommerce_factura_odoo (
    factura_id              INTEGER PRIMARY KEY, -- account.move id
    nombre                  TEXT,                -- name, 'FE85921'
    tipo                    TEXT,                -- move_type (out_invoice / out_refund)
    estado                  TEXT,                -- state (posted / cancel)
    estado_pago             TEXT,                -- payment_state ('reversed' = anulada)
    referencia              TEXT,                -- ref: '#188770' en las de Shopify
    origen                  TEXT,                -- invoice_origin: el pedido de Odoo 'S215884'
    referencia_pago_shopify TEXT,                -- shopify_payment_ref
    referencia_pago         TEXT,                -- payment_reference
    revierte_a_id           INTEGER,             -- reversed_entry_id: la factura que anula
    total                   NUMERIC,             -- amount_total (positivo también en las NC)
    total_firmado           NUMERIC,             -- amount_total_signed (negativo en las NC)
    fecha                   DATE,                -- invoice_date
    compania_id             INTEGER,
    write_date              TIMESTAMP,           -- marca de la carga incremental (UTC)
    _loaded_at              TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_bi_ec_factura_origen ON marts.bi_ecommerce_factura_odoo (origen);
CREATE INDEX IF NOT EXISTS ix_bi_ec_factura_ref ON marts.bi_ecommerce_factura_odoo (referencia);
CREATE INDEX IF NOT EXISTS ix_bi_ec_factura_spref ON marts.bi_ecommerce_factura_odoo (referencia_pago_shopify);
CREATE INDEX IF NOT EXISTS ix_bi_ec_factura_revierte ON marts.bi_ecommerce_factura_odoo (revierte_a_id);

-- ── Lectura para la intranet ─────────────────────────────────────────────────
GRANT SELECT ON
    marts.bi_shopify_pedido,
    marts.bi_shopify_transaccion,
    marts.bi_ecommerce_pedido_odoo,
    marts.bi_ecommerce_factura_odoo
TO intranet_ro;
