"""
refrescar_mv_dashboards.py — Refresca las vistas materializadas que consumen los
dashboards de la INTRANET (app `apps/dashboards` del repo `proyecto pocion/intranet`).

DDL de esas vistas: sql/marts/23_mv_dashboards.sql. Contrato de datos y detalle
de cada vista: docs/dashboards_intranet.md.

Se llama desde run_dw.py después de la carga incremental (cron horario de
Railway) y también se puede correr a mano:

    python refrescar_mv_dashboards.py                 # todas
    python refrescar_mv_dashboards.py --mv mv_ventas_dia
    python refrescar_mv_dashboards.py --no-concurrente  # si alguna nunca se pobló

Cada refresco se registra en `marts.bi_mv_refresh` (la intranet lo lee para
invalidar su caché y mostrar "datos actualizados hace X").

⚠ DOS DETALLES QUE IMPORTAN
1. `REFRESH MATERIALIZED VIEW CONCURRENTLY` **no puede correr dentro de una
   transacción** → la conexión va en autocommit. CONCURRENTLY es lo que permite
   que la intranet siga leyendo mientras se refresca (sin él, la vista queda
   bloqueada varios segundos y los tableros se congelan).
2. CONCURRENTLY exige que la vista **ya esté poblada** y tenga un índice ÚNICO.
   Si falla por eso, se reintenta sin CONCURRENTLY automáticamente.
"""
import argparse
import logging
import time

from classes.db_loader import DBLoader

# ── VENTAS (sql/marts/23_mv_dashboards.sql) — se refrescan en CADA tick ─────────
# Orden: las 4 primeras son independientes entre sí (leen de v_ventas_bi o de
# bi_presupuesto) y van de la más barata a la más cara, para que un fallo tardío no
# deje todo sin refrescar.
# ⚠ `mv_ventas_presupuesto_mes` va SIEMPRE AL FINAL: lee de mv_ventas_mes y de
# mv_presupuesto_mes, así que necesita que ambas estén ya refrescadas o mostraría el
# cruce contra datos viejos.
#
# Las tres de la fase 2 (sql/marts/27_ventas_dashboards_fase2.sql) son
# INDEPENDIENTES: `mv_ventas_kit_mes` lee de v_ventas_producto y las otras dos de
# v_ventas_bi, ninguna de otra MV. Van después de las de fase 1 solo por coste: si
# el tick se queda sin tiempo, es mejor perder la recompra que el Resumen.
MVS_VENTAS = (
    "mv_presupuesto_mes",
    "mv_ventas_kpi_mes",
    "mv_ventas_dia",
    "mv_ventas_mes",
    "mv_ventas_presupuesto_mes",
    "mv_ventas_kit_mes",          # fase 2 — unidades a nivel de kit
    "mv_ventas_cliente_primera",  # fase 2 — primera/última compra por cliente
    "mv_ventas_recompra",         # fase 2 — tasa de recompra (la más cara de las 3)
    # Devoluciones (notas crédito) por empresa × mes × canal. Va en los ticks LIGEROS porque sale
    # del hecho, que cambia cada 15 min. ⚠ No deriva de ninguna otra MV: no hay orden que respetar.
    "mv_ventas_devoluciones_mes",
)

# ── CONTABILIDAD (sql/marts/26_contabilidad_dashboards.sql) — solo en el tick :00 ─
# Son de grano MENSUAL y salen de asientos contables, no de facturas al minuto: 15
# minutos de frescura no aportan nada y en los ticks ligeros las líneas nuevas llegan
# todavía sin `categoria`, así que el panel de canales mostraría un bucket
# '(sin categoria)' que se vacía al cierre de cada hora.
#
# ⚠ `mv_contab_cuenta_mes` va PRIMERA y no es negociable: las tres siguientes DERIVAN
# de ella. Si se refrescaran al revés, servirían los datos del refresco anterior con
# un `refreshed_at` nuevo — la intranet invalidaría su caché y mostraría datos viejos
# como si fueran frescos, sin que nada lo delate.
MVS_CONTAB = (
    "mv_contab_cuenta_mes",      # base: de ella derivan las tres siguientes
    "mv_contab_detalle_mes",     # detalle por dimensiones (escanea el hecho)
    "mv_balance_mes",            # deriva de la anterior
    "mv_pyg_mes",                # deriva de la anterior
    "mv_flujo_mes",              # deriva de la anterior
    "mv_contab_tercero_mes",     # independiente (escanea el hecho)
    "mv_contab_centro_mes",      # independiente
    "mv_contab_canal_mes",       # independiente
)


# ── NIELSEN (sql/marts/28_nielsen_dashboards.sql) — solo en el tick :00 ─────────
# El panel de Nielsen es SEMANAL y llega por un Excel que se carga aparte: refrescarlo
# cada 15 minutos no puede aportar un dato nuevo, solo escanear 573.013 filas de balde.
#
# ⚠ `mv_nielsen_item_semana` es casi 1:1 con el origen y va DESPUÉS de la agregada, que
# es la que usan todos los paneles: si el tick se queda sin tiempo, es mejor perder el
# ranking de productos que el share.
MVS_NIELSEN = (
    "mv_nielsen_semana",
    "mv_nielsen_item_semana",
)


# ── CUENTAS CLAVE (sql/marts/29_cuentas_clave_dashboards.sql) — tick :00 ────────
# El sell-out y el inventario llegan por `cargar_cclave_intranet.py` (desde el
# 2026-11-23; antes `cargar_cuentas_clave.py` y 19 archivos de Drive), que corre en este
# mismo tick justo antes: entre tick y tick no hay un dato nuevo que ganar. Son tres
# de las MV más baratas del lote.
#
# ⚠ `mv_cclave_venta_mes` va primera porque es la que alimenta los KPIs y el ratio; el
# inventario es una FOTO y el catálogo de tiendas casi no cambia, así que si el tick se
# queda sin tiempo son los dos que mejor se pueden perder.
MVS_CCLAVE = (
    "mv_cclave_venta_mes",
    "mv_cclave_inventario",
    "mv_cclave_tienda",
)


# ── CARTERA (sql/marts/30_cartera_dashboards.sql) — tick :00 ───────────────────
# Sale del hecho contable, que el ETL sí actualiza cada 15 minutos, pero la cartera
# se mira por la mañana y se gestiona por días: una factura no cambia de rango de
# mora en un cuarto de hora. Con 6.018 filas de origen el refresco es barato, así
# que va en el tick de la hora junto al resto de lo mensual.
#
# ⚠ Esta MV NO materializa los días de atraso ni el rango de mora: dependen de HOY
# y quedarían congelados en el instante del refresco. Los calcula la intranet
# contra CURRENT_DATE. Por eso aquí no hay orden que respetar ni MV derivada.
MVS_CARTERA = (
    "mv_cartera_saldo",
)

# ── MARKETING (sql/marts/31_marketing_dashboards.sql) — tick :00 ──────────────
# Las cuatro fuentes (Supermetrics, GA4, Search Console y Shopify) son de grano
# DIARIO y `cargar_marketing.py` no carga el día en curso, así que entre tick y
# tick NO hay un dato nuevo que ganar: refrescar cada 15 minutos solo gastaría
# tiempo. Va en el tick de la hora, después de la carga.
#
# ⚠ Las tres son independientes entre sí: no hay orden que respetar. Se dice
# explícitamente porque en contabilidad sí lo hay y el motivo es feo — refrescar
# una derivada antes que su origen sirve los datos del refresco anterior con un
# `refreshed_at` nuevo, y la intranet los muestra como frescos.
#
# ⚠ `mv_marketing_gasto_dia` convierte con `bi_trm_dia`, que llena el mismo
# loader. Si se refrescara ANTES de cargar la TRM del día, el gasto de ese día
# saldría con la tasa anterior (no NULL: la MV usa la vigente más reciente). Por
# eso el paso 2b de `run_dw.py` va antes que este refresco.
MVS_MARKETING = (
    "mv_marketing_gasto_dia",
    "mv_marketing_web_dia",
    "mv_marketing_atribucion_dia",
)

# ── COMPRAS (sql/marts/35_compras_dashboards.sql) — se refrescan en CADA tick ───
# Salen del HECHO, que el ETL actualiza cada 15 minutos, así que aquí sí hay dato nuevo entre tick
# y tick (al contrario que Nielsen, cuentas clave o contabilidad, que son semanales/mensuales).
#
# Coste MEDIDO (2026-08-12): mes 2,2 s · kpi 1,9 s · oc 0,8 s · recompra 2,9 s = **7,8 s** en total,
# sobre un tick ligero de ~96 s ⇒ +8 %. Por eso van en cada tick y no en el `:00`.
#
# ⚠ Ninguna DERIVA de otra, así que no hay orden que respetar: las cuatro leen de
# `v_compras_producto` / `dim_orden_compra` directamente. Se dice explícitamente porque en
# contabilidad y en ventas sí hay derivadas y el orden ahí no es negociable.
MVS_COMPRAS = (
    "mv_compras_mes",
    "mv_compras_kpi_mes",
    "mv_compras_oc",
    "mv_compras_recompra",
)

# ── MAPA DE CLIENTES (sql/marts/39_tercero_geo.sql) — tick :00 ─────────────────
# Para los mapas de calor: venta por mes × tercero × canal con la geografía del tercero. Un mapa
# no gana nada con 15 minutos de frescura, y la geografía del tercero cambia por días.
# ⚠⚠ DERIVA de `mv_ventas_mes`, así que va AL FINAL de `MVS` y NO en los ticks ligeros: refrescarla
# antes que su origen publicaría el mapa del tick anterior con un `refreshed_at` nuevo, y la
# intranet lo mostraría como fresco (la misma trampa que contabilidad y presupuesto, arriba).
MVS_GEO = (
    "mv_clientes_geo_mes",
)

# Las que corren en TODOS los ticks (ligeros y completo): su origen cambia cada 15 minutos.
MVS_LIGERAS = MVS_VENTAS + MVS_COMPRAS

MVS = (MVS_LIGERAS + MVS_CONTAB + MVS_NIELSEN + MVS_CCLAVE + MVS_CARTERA
       + MVS_MARKETING + MVS_GEO)


# ── QUE MV DEPENDE DE CADA TABLA DE ATERRIZAJE `bi_*` ──────────────────────────
# Lo usan los cargadores de Drive (`cargar_bi_datasets.py`, `cargar_cuentas_clave.py`)
# para refrescar SOLO lo que acaban de tocar: si cambia el Excel del presupuesto no hay
# ninguna razon para reescanear las 573.013 filas de Nielsen.
#
# Vive aqui y no en cada cargador porque es conocimiento de las MV; duplicado en dos
# scripts se desincroniza en cuanto alguien anada una MV.
#
# ⚠ El orden dentro de cada tupla NO es negociable donde hay derivadas:
# `mv_ventas_presupuesto_mes` lee de `mv_presupuesto_mes`. Al reves publicaria el cruce
# contra el presupuesto ANTERIOR con un `refreshed_at` nuevo — la intranet invalidaria su
# cache y mostraria el dato viejo como fresco, sin que nada lo delatara.
#
# Las `bi_*` que NO aparecen aqui no tienen MV encima (bi_lineas, bi_ofertas,
# bi_clientes_impulso, bi_cuentas_clave, bi_cliente_credito) o solo se usaron como
# semilla de una sola vez (bi_cartera, en 30_cartera_dashboards.sql): recargarlas no
# obliga a refrescar nada. Las `bi_marketing_*`/`bi_trm_dia` tampoco estan porque su
# cargador hace UPSERT, no recarga completa.
MVS_POR_TABLA = {
    "bi_presupuesto":          ("mv_presupuesto_mes", "mv_ventas_presupuesto_mes"),
    "bi_nielsen":              ("mv_nielsen_semana", "mv_nielsen_item_semana"),
    "bi_cuentas_clave_ventas": ("mv_cclave_venta_mes",),
    "bi_inventario_cclave":    ("mv_cclave_inventario",),
    "bi_tiendas_cclave":       ("mv_cclave_tienda",),
}


def refrescar_dependientes(tablas, concurrente: bool = True) -> dict:
    """
    Refresca las MV que dependen de las tablas `bi_*` recien cargadas.

    Pensado para llamarse al final de un cargador de Drive: recargar la tabla NO
    actualiza la MV, asi que sin esto el dato nuevo no se ve en el tablero hasta el
    siguiente tick del cron (hasta 1 hora en Nielsen y cuentas clave, que solo se
    refrescan en el tick :00).

    `tablas` = nombres de tabla SIN esquema, solo las que cargaron BIEN. Refrescar
    despues de una carga fallida solo serviria para sellar el dato viejo con una marca
    de tiempo fresca, que es peor que no refrescar.

    Devuelve el mismo dict que refrescar(); {'ok': [], 'fallidas': []} si no hay nada
    que refrescar.
    """
    pendientes = []
    for tabla in tablas:
        for mv in MVS_POR_TABLA.get(tabla, ()):
            if mv not in MVS:
                # Un typo aqui seria invisible: REFRESH fallaria en produccion y el
                # cargador lo tragaria en su try/except.
                logging.warning("MVS_POR_TABLA: '%s' no esta en MVS; se ignora", mv)
                continue
            if mv not in pendientes:      # dedup conservando el orden (importa)
                pendientes.append(mv)

    if not pendientes:
        logging.info("Nada que refrescar: ninguna MV depende de %s", ", ".join(tablas) or "(nada)")
        return {"ok": [], "fallidas": []}

    logging.info("Refrescando %s MV dependientes: %s", len(pendientes), ", ".join(pendientes))
    return refrescar(mvs=pendientes, concurrente=concurrente)


def _registrar(cur, mv: str, filas, duracion_ms: int, ok: bool, error: str | None) -> None:
    """Deja constancia en marts.bi_mv_refresh (upsert por mv_name)."""
    cur.execute(
        """
        INSERT INTO marts.bi_mv_refresh (mv_name, refreshed_at, filas, duracion_ms, ok, error)
        VALUES (%s, now(), %s, %s, %s, %s)
        ON CONFLICT (mv_name) DO UPDATE
           SET refreshed_at = now(),
               filas        = EXCLUDED.filas,
               duracion_ms  = EXCLUDED.duracion_ms,
               ok           = EXCLUDED.ok,
               error        = EXCLUDED.error
        """,
        (mv, filas, duracion_ms, ok, (error or "")[:2000] or None),
    )


def refrescar(mvs=None, concurrente: bool = True, completa: bool = True) -> dict:
    """
    Refresca las MV indicadas. Un fallo en una NO detiene las demás: el cron del
    ETL nunca debe caerse porque un tablero no se pudo refrescar.

    `completa=False` (los ticks ligeros del cron, :15/:30/:45) refresca solo las que
    salen del HECHO —VENTAS y COMPRAS— y salta contabilidad, Nielsen, cuentas clave y
    marketing: ninguna de esas puede tener un dato nuevo entre tick y tick, porque su
    origen es mensual, semanal o se carga a demanda — ver el comentario de cada tupla.

    Devuelve {'ok': [...], 'fallidas': [(mv, error), ...]}.
    """
    if mvs is None:
        mvs = MVS if completa else MVS_LIGERAS
    resultado = {"ok": [], "fallidas": []}

    with DBLoader().get_connection() as conn:
        # REFRESH ... CONCURRENTLY no admite transacción.
        conn.autocommit = True
        cur = conn.cursor()

        for mv in mvs:
            t0 = time.perf_counter()
            modo = "CONCURRENTLY " if concurrente else ""
            try:
                try:
                    cur.execute(f"REFRESH MATERIALIZED VIEW {modo}marts.{mv}")
                except Exception as exc:
                    # Nunca poblada / sin índice único → reintento sin CONCURRENTLY.
                    if not concurrente:
                        raise
                    logging.warning(
                        "%s: CONCURRENTLY falló (%s). Reintentando sin CONCURRENTLY.",
                        mv, str(exc).splitlines()[0],
                    )
                    cur.execute(f"REFRESH MATERIALIZED VIEW marts.{mv}")

                dur_ms = int((time.perf_counter() - t0) * 1000)
                cur.execute(f"SELECT count(*) FROM marts.{mv}")
                filas = cur.fetchone()[0]

                _registrar(cur, mv, filas, dur_ms, True, None)
                resultado["ok"].append(mv)
                logging.info("MV %s refrescada: %s filas en %.1f s", mv, f"{filas:,}", dur_ms / 1000)

            except Exception as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                msg = str(exc).splitlines()[0]
                resultado["fallidas"].append((mv, msg))
                logging.exception("Fallo al refrescar la MV %s", mv)
                # El registro del fallo también es best-effort.
                try:
                    _registrar(cur, mv, None, dur_ms, False, msg)
                except Exception:
                    logging.warning("No se pudo registrar el fallo de %s en bi_mv_refresh", mv)

        cur.close()

    logging.info(
        "Refresco de MV terminado: %s ok, %s fallidas%s",
        len(resultado["ok"]),
        len(resultado["fallidas"]),
        f" ({', '.join(mv for mv, _ in resultado['fallidas'])})" if resultado["fallidas"] else "",
    )
    return resultado


def main() -> None:
    ap = argparse.ArgumentParser(description="Refresca las MV de los dashboards de la intranet.")
    ap.add_argument("--mv", action="append", choices=list(MVS),
                    help="Refrescar solo esta MV (repetible). Por defecto: todas.")
    ap.add_argument("--solo-ventas", action="store_true",
                    help="Saltar las MV de contabilidad (lo que hace el cron en los ticks ligeros).")
    ap.add_argument("--no-concurrente", action="store_true",
                    help="Usar REFRESH sin CONCURRENTLY (bloquea lecturas; solo para la 1.ª carga).")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    refrescar(tuple(args.mv) if args.mv else None,
              concurrente=not args.no_concurrente,
              completa=not args.solo_ventas)


if __name__ == "__main__":
    main()
