"""
migrar_ventas_mes_con_dia.py — Cambia `marts.mv_ventas_mes` por la versión con el DÍA
(`fecha`) SIN dejar los tableros sin vista (2026-12-16).

POR QUÉ NO SE EJECUTA EL 23 A SECAS. `23_mv_dashboards.sql` hace DROP ... CASCADE + CREATE:
mientras reconstruye (~1-2 min) la intranet, el portal B2B y los correos no tienen de dónde
leer la venta, y el CASCADE se lleva `mv_ventas_presupuesto_mes` y `mv_clientes_geo_mes`, que
viven en dos archivos distintos. Aquí se construye AL LADO, se COMPARA y se intercambia el
nombre en UNA transacción. Medido el 2026-12-16: 6,7 s desde un portátil (son ~40 ALTER y cada uno
viaja a Railway); quien lea en ese rato espera, no falla.

    python migrar_ventas_mes_con_dia.py              # construye y compara; NO intercambia
    python migrar_ventas_mes_con_dia.py --aplicar    # construye, compara e intercambia
    python migrar_ventas_mes_con_dia.py --revertir   # vuelve a la vista anterior (_previa)
    python migrar_ventas_mes_con_dia.py --limpiar    # borra las _previa (al día siguiente)

QUÉ LO HACE SEGURO
1. Toma el MISMO advisory lock que `run_dw.py`: ningún tick del cron corre a la vez, así que el
   hecho no cambia entre que se refresca la vista vieja y se construye la nueva. Sin eso, la
   comparación daría diferencias que son facturas nuevas y no un error. Los ticks que caigan
   dentro se omiten solos (salen con 0) y el siguiente recupera lo que falte.
2. Compara venta, venta con IVA, total factura y unidades por mes × canal, y la venta por
   DÍA × canal contra `mv_ventas_dia`. Si algo difiere, borra lo construido y sale con 1.
3. Las dependientes se copian de su definición VIVA (`pg_get_viewdef`), no de un archivo: quedan
   idénticas a lo que hay en producción. La principal sale del 23, así que el archivo y la base
   no pueden divergir.
4. Nada se borra al intercambiar: la anterior queda como `*_previa`. Ojo, el cron NO refresca las
   `_previa`; `--revertir` las refresca antes de devolverles el nombre.
"""
import argparse
import logging
import re
import sys
import time

import psycopg2

from classes.db_loader import DBLoader
from run_dw import LOCK_KEY

PRINCIPAL = "mv_ventas_mes"
#: Las que cuelgan de ella (medido con pg_depend el 2026-12-16; se vuelve a medir al correr).
DEPENDIENTES = ("mv_ventas_presupuesto_mes", "mv_clientes_geo_mes")
TODAS = (PRINCIPAL,) + DEPENDIENTES
DDL = "sql/marts/23_mv_dashboards.sql"
#: Diferencia máxima tolerada, en pesos o unidades, por celda mes × canal. Las sumas son
#: NUMERIC, así que lo esperado es 0 exacto.
TOLERANCIA = 0.01


def _renombrar(texto: str, sufijo: str) -> str:
    """Añade el sufijo a las tres vistas y a sus índices (`ux_mv_…`, `ix_mv_…_campo`)."""
    for mv in TODAS:
        # Primero los índices: llevan el nombre de la vista DENTRO, con campo detrás.
        texto = re.sub(rf"\b((?:ux|ix)_{mv}(?:_[a-z_]+)?)\b", rf"\1{sufijo}", texto)
        texto = re.sub(rf"\bmarts\.{mv}\b", f"marts.{mv}{sufijo}", texto)
        # `pg_get_viewdef` califica las columnas con el nombre de la tabla cuando esta no
        # lleva alias: `mv_ventas_mes.periodo_aaaamm`.
        texto = re.sub(rf"(?<![.\w]){mv}\.", f"{mv}{sufijo}.", texto)
    return texto


def _ddl_principal() -> str:
    """El bloque CREATE + índices + COMMENT de la principal, tal cual está en el 23."""
    with open(DDL, encoding="utf-8") as f:
        sql = f.read()
    inicio = sql.index(f"CREATE MATERIALIZED VIEW marts.{PRINCIPAL} AS")
    comentario = sql.index(f"COMMENT ON MATERIALIZED VIEW marts.{PRINCIPAL} IS")
    # ⚠ El final es `';` a fin de línea y no el primer `;`: el texto del comentario lleva uno
    # dentro («lo que el cliente PAGA; NO es…») y cortar ahí dejaba la cadena sin cerrar.
    fin = sql.index("';\n", comentario) + 2
    bloque = sql[inicio:fin]
    if "AS fecha,\n" not in bloque:
        raise RuntimeError("El 23 no trae la columna `fecha`: no hay nada que migrar.")
    return bloque


def _existe(cur, mv: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"marts.{mv}",))
    return cur.fetchone()[0]


def _indices(cur, mv: str) -> list:
    cur.execute("SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'marts' AND tablename = %s ORDER BY indexname", (mv,))
    return cur.fetchall()


def _comprobar_dependientes(cur) -> None:
    """Si apareció una dependiente nueva, el intercambio la dejaría leyendo la vista vieja."""
    cur.execute("""
        WITH RECURSIVE d AS (
            SELECT c.oid, c.relname FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'marts' AND c.relname = %s
            UNION
            SELECT c2.oid, c2.relname FROM d
            JOIN pg_depend p ON p.refobjid = d.oid AND p.classid = 'pg_rewrite'::regclass
            JOIN pg_rewrite r ON r.oid = p.objid
            JOIN pg_class c2 ON c2.oid = r.ev_class
            WHERE c2.oid <> d.oid
        ) SELECT relname FROM d WHERE relname <> %s""", (PRINCIPAL, PRINCIPAL))
    vivas = {f[0] for f in cur.fetchall()}
    if vivas != set(DEPENDIENTES):
        raise RuntimeError(f"Dependientes de {PRINCIPAL}: esperaba {sorted(DEPENDIENTES)} y hay "
                           f"{sorted(vivas)}. Actualiza DEPENDIENTES antes de seguir.")


def _borrar(cur, sufijo: str) -> None:
    """Dependientes primero, y SIN CASCADE: si algo más colgara de ellas, tiene que fallar."""
    for mv in DEPENDIENTES + (PRINCIPAL,):
        cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS marts.{mv}{sufijo}")


def _permisos(cur, mv: str, sufijo: str) -> None:
    """Copia los SELECT concedidos a otros roles: al crear la vista nacen sin ninguno."""
    cur.execute("""
        SELECT r.rolname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        JOIN pg_roles r ON r.oid = a.grantee
        WHERE n.nspname = 'marts' AND c.relname = %s
          AND a.privilege_type = 'SELECT' AND a.grantee <> c.relowner""", (mv,))
    roles = [f[0] for f in cur.fetchall()]
    if "intranet_ro" not in roles:
        raise RuntimeError(f"{mv} no tiene concedido `intranet_ro`: algo no es como se esperaba.")
    for rol in roles:
        cur.execute(f'GRANT SELECT ON marts.{mv}{sufijo} TO "{rol}"')
    logging.info("  permisos de %s: %s", mv, ", ".join(roles))


def _construir(cur) -> None:
    _borrar(cur, "_nueva")
    for mv in ("mv_ventas_dia", PRINCIPAL):
        t0 = time.perf_counter()
        cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY marts.{mv}")
        logging.info("Refrescada %s (para comparar) en %.1f s", mv, time.perf_counter() - t0)

    t0 = time.perf_counter()
    cur.execute(_renombrar(_ddl_principal(), "_nueva"))
    logging.info("Construida %s_nueva en %.1f s", PRINCIPAL, time.perf_counter() - t0)

    for mv in DEPENDIENTES:
        t0 = time.perf_counter()
        cur.execute("SELECT pg_get_viewdef(%s::regclass), obj_description(%s::regclass)",
                    (f"marts.{mv}", f"marts.{mv}"))
        definicion, comentario = cur.fetchone()
        nueva = _renombrar(f"CREATE MATERIALIZED VIEW marts.{mv} AS\n{definicion}", "_nueva")
        # Si la definición no nombrara la principal CON esquema (depende del search_path), la
        # dependiente nueva quedaría colgada de la vista VIEJA, sin ningún error.
        if f"marts.{PRINCIPAL}_nueva" not in nueva:
            raise RuntimeError(f"La definicion de {mv} no apunta a marts.{PRINCIPAL}.")
        cur.execute(nueva)
        for _nombre, indexdef in _indices(cur, mv):
            cur.execute(_renombrar(indexdef, "_nueva"))
        if comentario:
            cur.execute(f"COMMENT ON MATERIALIZED VIEW marts.{mv}_nueva IS %s", (comentario,))
        logging.info("Construida %s_nueva en %.1f s", mv, time.perf_counter() - t0)

    for mv in TODAS:
        _permisos(cur, mv, "_nueva")
        cur.execute(f"ANALYZE marts.{mv}_nueva")


def _comparar(cur) -> bool:
    bien = True
    medidas = ("venta", "venta_con_iva", "venta_total_factura", "unidades")
    sumas = ", ".join(f"COALESCE(SUM({m}), 0) AS {m}" for m in medidas)
    difs = ", ".join(f"MAX(ABS(COALESCE(a.{m}, 0) - COALESCE(b.{m}, 0)))" for m in medidas)
    cur.execute(f"""
        WITH a AS (SELECT periodo_aaaamm, categoria, {sumas}
                   FROM marts.{PRINCIPAL} GROUP BY 1, 2),
             b AS (SELECT periodo_aaaamm, categoria, {sumas}
                   FROM marts.{PRINCIPAL}_nueva GROUP BY 1, 2)
        SELECT count(*), {difs}
        FROM a FULL OUTER JOIN b USING (periodo_aaaamm, categoria)""")
    celdas, *maximos = cur.fetchone()
    for medida, dif in zip(medidas, maximos):
        logging.info("  mes x canal  %-20s dif maxima %s en %s celdas", medida, dif, celdas)
        bien &= float(dif or 0) <= TOLERANCIA

    cur.execute(f"""
        WITH a AS (SELECT fecha, categoria, SUM(venta) AS venta, SUM(unidades) AS unidades
                   FROM marts.mv_ventas_dia GROUP BY 1, 2),
             b AS (SELECT fecha, categoria, SUM(venta) AS venta, SUM(unidades) AS unidades
                   FROM marts.{PRINCIPAL}_nueva GROUP BY 1, 2)
        SELECT count(*), MAX(ABS(COALESCE(a.venta, 0) - COALESCE(b.venta, 0))),
               MAX(ABS(COALESCE(a.unidades, 0) - COALESCE(b.unidades, 0)))
        FROM a FULL OUTER JOIN b USING (fecha, categoria)""")
    celdas, venta, unidades = cur.fetchone()
    logging.info("  DIA x canal contra mv_ventas_dia: venta %s, unidades %s en %s celdas",
                 venta, unidades, celdas)
    bien &= float(venta or 0) <= TOLERANCIA and float(unidades or 0) <= TOLERANCIA

    # La de presupuesto tiene que salir igual. La geográfica puede moverse si entró un cliente
    # nuevo desde su último refresco (va en el tick :00), así que se informa y no bloquea.
    for mv, bloquea in (("mv_ventas_presupuesto_mes", False), ("mv_clientes_geo_mes", False)):
        cur.execute(f"SELECT (SELECT count(*) FROM marts.{mv}), "
                    f"(SELECT count(*) FROM marts.{mv}_nueva)")
        antes, ahora = cur.fetchone()
        logging.info("  %s: %s filas -> %s", mv, antes, ahora)
        bien &= not bloquea or antes == ahora
        bien &= ahora > 0

    cur.execute(f"SELECT (SELECT count(*) FROM marts.{PRINCIPAL}), "
                f"(SELECT count(*) FROM marts.{PRINCIPAL}_nueva)")
    antes, ahora = cur.fetchone()
    logging.info("  %s: %s filas -> %s (+%.1f %%)", PRINCIPAL, f"{antes:,}", f"{ahora:,}",
                 (ahora / antes - 1) * 100)
    return bien


def _intercambiar(conn, *, sale: str, entra: str, intentos: int = 6) -> None:
    """`X` → `X{sale}` y `X{entra}` → `X`, con sus índices, en UNA transacción."""
    for n in range(1, intentos + 1):
        conn.autocommit = False
        cur = conn.cursor()
        try:
            # Con 5 s de espera como mucho: un ALTER en cola bloquea a TODO el que lea detrás.
            cur.execute("SET LOCAL lock_timeout = '5s'")
            t0 = time.perf_counter()
            for mv in TODAS:
                viejos = [i for i, _ in _indices(cur, mv)]
                nuevos = [i for i, _ in _indices(cur, f"{mv}{entra}")]
                cur.execute(f"ALTER MATERIALIZED VIEW marts.{mv} RENAME TO {mv}{sale}")
                for i in viejos:
                    cur.execute(f"ALTER INDEX marts.{i} RENAME TO {i}{sale}")
                cur.execute(f"ALTER MATERIALIZED VIEW marts.{mv}{entra} RENAME TO {mv}")
                for i in nuevos:
                    cur.execute(f"ALTER INDEX marts.{i} RENAME TO {i.removesuffix(entra)}")
            # La intranet invalida su caché con esta marca.
            cur.execute("UPDATE marts.bi_mv_refresh SET refreshed_at = now(), ok = TRUE, "
                        "error = NULL WHERE mv_name = ANY(%s)", (list(TODAS),))
            conn.commit()
            logging.info("Intercambio hecho en %.0f ms", (time.perf_counter() - t0) * 1000)
            return
        except psycopg2.errors.LockNotAvailable:
            conn.rollback()
            logging.warning("Otra sesion tiene la vista (intento %s de %s)", n, intentos)
            time.sleep(5)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    raise RuntimeError("No se pudo tomar el bloqueo: no se cambio nada. Reintentar.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    grupo = ap.add_mutually_exclusive_group()
    grupo.add_argument("--aplicar", action="store_true")
    grupo.add_argument("--revertir", action="store_true")
    grupo.add_argument("--limpiar", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    with DBLoader().get_connection() as conn:
        conn.autocommit = True
        cur = conn.cursor()
        for _ in range(30):                       # un tick completo dura ~4 min
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
            if cur.fetchone()[0]:
                break
            logging.info("El ETL esta corriendo; espero 20 s")
            time.sleep(20)
        else:
            logging.error("El ETL no solto el candado en 10 min. No se toco nada.")
            return 1

        if args.limpiar:
            _borrar(cur, "_previa")
            logging.info("Borradas las _previa")
            return 0

        if args.revertir:
            if not all(_existe(cur, f"{mv}_previa") for mv in TODAS):
                logging.error("No estan las tres _previa: no se puede revertir asi.")
                return 1
            for mv in TODAS:
                cur.execute(f"REFRESH MATERIALIZED VIEW marts.{mv}_previa")
            _borrar(cur, "_nueva")
            _intercambiar(conn, sale="_nueva", entra="_previa")
            logging.info("Revertido. Las que tenian el dia quedan como _nueva.")
            return 0

        if _existe(cur, f"{PRINCIPAL}_previa"):
            logging.error("Ya hay una _previa: la migracion ya se aplico. Usa --limpiar o "
                          "--revertir.")
            return 1
        _comprobar_dependientes(cur)
        try:
            _construir(cur)
            cuadra = _comparar(cur)
        except Exception:
            # Sin esto, un fallo a mitad deja ~0,8 GB de vistas `_nueva` que nadie usa.
            _borrar(cur, "_nueva")
            raise
        if not cuadra:
            _borrar(cur, "_nueva")
            logging.error("NO CUADRA: se borro lo construido y no se intercambio nada.")
            return 1
        if not args.aplicar:
            _borrar(cur, "_nueva")
            logging.info("CUADRA. Ensayo: se borro lo construido. Repite con --aplicar.")
            return 0
        _intercambiar(conn, sale="_previa", entra="_nueva")
        logging.info("Aplicado. Mañana, si todo va bien: --limpiar")
        return 0


if __name__ == "__main__":
    sys.exit(main())
