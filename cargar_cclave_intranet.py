"""
cargar_cclave_intranet.py — CUENTAS CLAVE: de la intranet a `marts`.

Desde el 2026-11-23 el sell-out y el inventario de los retailers ya NO se dejan en Drive:
el KAM los sube en la intranet (Tableros -> Cargas de cuentas clave), donde se validan y
quedan con su archivo de origen y su fecha de subida. Este módulo copia lo VIGENTE de
allí a las tablas de siempre, y nada más cambia: las MV `mv_cclave_*`, su DDL
(`sql/marts/29_cuentas_clave_dashboards.sql`) y el tablero siguen igual.

    intranet (GET .../export/, HTTPS)  --este módulo-->  marts.bi_cuentas_clave_ventas
                                                         marts.bi_inventario_cclave
                                                         marts.bi_tiendas_cclave
                                                         marts.bi_cclave_cliente (upsert)

Uso:
    python cargar_cclave_intranet.py comparar          # solo mira: intranet vs marts
    python cargar_cclave_intranet.py cargar            # copia lo que haya cambiado
    python cargar_cclave_intranet.py cargar --forzar   # salta la guarda de caída

En el cron lo llama `run_dw.py` en el tick :00, antes del refresco de las MV.

⚠⚠ REEMPLAZA a `cargar_cuentas_clave.py` (el cargador desde Drive), que queda bloqueado:
para cuatro retailers los Excel del histórico ya no están en Drive, y ese cargador
reescribe la tabla ENTERA con lo que encuentre, así que correrlo borraría su histórico.

⚠⚠ Se lee por HTTPS, NO por una conexión a la base (2026-11-25). El ETL y la intranet
viven en proyectos distintos de Railway y la base de producción de la intranet no tiene
puerto público —ni se le abre uno para esto: ahí están los usuarios y los pagos—. La
intranet expone lo vigente en `GET /api/v1/dashboards-cclave/export/<que>/`, de solo
lectura, con un token que solo conocen los dos servicios. Dos variables:

    INTRANET_CCLAVE_API     la URL de la intranet (https://…, sin barra final)
    INTRANET_CCLAVE_TOKEN   el mismo valor que `CCLAVE_EXPORT_TOKEN` en la intranet

Sin las dos este módulo NO hace nada y lo dice: no es un error, es que el puente aún no
se ha encendido.

Cuatro guardas, porque el daño de equivocarse aquí es el tablero entero sin sell-out:

0. Las ventas llegan en varios lotes. Si alguien aplica o revierte una carga entre el
   primero y el último, la copia mezclaría dos fotos: cada lote trae la `version` del
   conjunto y, si cambia a mitad de camino, se descarta la copia (se repite en el tick
   siguiente). Lo mismo si la intranet no responde: `marts` conserva lo anterior.

1. Si la intranet devuelve CERO filas de sell-out, no se toca `marts`.
2. Si un retailer que hoy tiene sell-out en `marts` desaparece o pierde más de la mitad
   de sus unidades, no se toca `marts` (salvo `--forzar`). Un mes reexpresado mueve un
   retailer unos puntos; perder la mitad es una carga revertida por error o un fallo.
3. Si nada cambió desde la última copia, no se recarga: así `_loaded_at` —que la MV de
   inventario publica como la fecha de la foto— no se mueve cada hora sin motivo.

El contrato está en la intranet: `apps/dashboards/services/cclave/exportacion.py`
(qué sale) y `docs/dashboards/cuentas-clave-cargas.md` (cómo se enciende).
"""
import logging
import os
import sys
from decimal import Decimal, InvalidOperation

import pandas as pd
import psycopg2
import psycopg2.extras  # noqa: F401  (lo usa DBLoader; se importa explícito)

sys.path.insert(0, ".")
from classes.db_loader import DBLoader  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

ENV_API = "INTRANET_CCLAVE_API"
ENV_TOKEN = "INTRANET_CCLAVE_TOKEN"
#: Tope de lotes por tabla. 200 lotes de 20.000 son 4 millones de filas: si se llega ahí
#: es que `siguiente` no avanza, y un bucle infinito contra la intranet es peor que abortar.
MAX_LOTES = 200
#: Caída de unidades de un retailer a partir de la cual se aborta (guarda 2).
CAIDA_MAXIMA = 0.5

# Las columnas de `bi_cuentas_clave_ventas` tal como las creó el cargador de Drive (son
# las del ANEXO del .pbix). ⚠ Se mandan TODAS aunque la mayoría vaya vacía: DBLoader se
# niega a recargar si falta una columna que la tabla tiene, porque una MV la podría leer.
COLS_VENTAS = ["CLIENTE", "FECHA", "PRODUCTO", "NOMBRE_TIENDA", "UNIDADES", "CANAL VENTA",
               "VENDEDOR", "VALORES", "CIUDAD", "NOMBRE_PRODUCTO", "TIENDA", "Nombre",
               "Campaña", "Sucursal", "ID_TIENDA"]
COLS_INV = ["CLIENTE", "PRODUCTO", "NOMBRE_TIENDA", "COD_CLIENTE", "INVENTARIO", "MAXIMO",
            "ID_TIENDA"]
#: Las dos que añade este módulo. Son aditivas: DBLoader las crea con ALTER TABLE.
COLS_ORIGEN = ["CARGA_ID", "ARCHIVO_ORIGEN", "SUBIDO_EN"]


# ── Leer la intranet ──────────────────────────────────────────────────────────

class LecturaIncompleta(RuntimeError):
    """La intranet no dio una foto coherente. `marts` no se toca."""


def _decimal(valor):
    """El texto exacto que manda la intranet, a `Decimal`. `None` se queda `None`."""
    if valor is None or valor == "":
        return None
    try:
        return Decimal(str(valor))
    except InvalidOperation as exc:
        raise LecturaIncompleta(f"cantidad ilegible en la respuesta: {valor!r}") from exc


def _pedir(sesion, base: str, que: str, desde_id: int) -> dict:
    """Un lote. Cualquier cosa que no sea un 200 con JSON es una lectura incompleta."""
    r = sesion.get(f"{base}/api/v1/dashboards-cclave/export/{que}/",
                   params={"desde_id": desde_id}, timeout=120)
    if r.status_code in (401, 403):
        raise LecturaIncompleta(
            f"la intranet rechazó el token ({r.status_code}). ¿{ENV_TOKEN} es el mismo "
            "valor que CCLAVE_EXPORT_TOKEN en el servicio web de la intranet?")
    if r.status_code != 200:
        raise LecturaIncompleta(f"{que}: la intranet respondió {r.status_code}")
    try:
        return r.json()
    except ValueError as exc:
        # Un 200 con HTML es el SPA de la intranet: la ruta no existe en ese despliegue.
        raise LecturaIncompleta(
            f"{que}: la respuesta no es JSON. ¿La intranet ya tiene desplegado el "
            "endpoint de exportación?") from exc


def _leer_tabla(sesion, base: str, que: str) -> tuple[pd.DataFrame, set]:
    """Todos los lotes de una tabla, y el conjunto de versiones que se vieron."""
    filas, versiones, columnas, desde = [], set(), None, 0
    for _ in range(MAX_LOTES):
        lote = _pedir(sesion, base, que, desde)
        columnas = lote["columnas"]
        versiones.add(lote["version"])
        filas.extend(lote["filas"])
        desde = lote["siguiente"]
        if desde is None:
            return pd.DataFrame(filas, columns=columnas), versiones
    raise LecturaIncompleta(f"{que}: más de {MAX_LOTES} lotes; la paginación no avanza")


def leer_intranet() -> dict | None:
    """
    Lo vigente de la intranet, como DataFrames. `None` si el puente no está configurado.

    Lanza `LecturaIncompleta` si la intranet no responde, rechaza el token o cambió
    mientras se leía. Quien llama NO debe tocar `marts` en ese caso.
    """
    base = (os.getenv(ENV_API) or "").strip().rstrip("/")
    token = (os.getenv(ENV_TOKEN) or "").strip()
    if not base or not token:
        return None
    if not base.startswith("https://"):
        # El token viaja en una cabecera: por http iría en claro.
        raise LecturaIncompleta(f"{ENV_API} tiene que empezar por https://")

    import requests          # perezoso: sin el puente encendido no hace falta

    sesion = requests.Session()
    sesion.headers.update({"Authorization": f"Bearer {token}",
                           "Accept": "application/json",
                           "User-Agent": "etl-cuentas-clave"})
    try:
        datos, versiones = {}, set()
        for que in ("retailers", "ventas", "inventario"):
            datos[que], vistas = _leer_tabla(sesion, base, que)
            versiones |= vistas
    except requests.RequestException as exc:
        # ⚠ Solo el TIPO: el mensaje de requests puede llevar la URL con parámetros.
        raise LecturaIncompleta(f"no se pudo leer la intranet ({type(exc).__name__})") from exc
    finally:
        sesion.close()

    if len(versiones) != 1:
        raise LecturaIncompleta(
            "alguien aplicó o revirtió una carga mientras se leía; la copia mezclaría "
            "dos fotos. Se repite en el siguiente tick.")

    datos["ventas"]["unidades"] = datos["ventas"]["unidades"].map(_decimal)
    for col in ("inventario", "maximo"):
        datos["inventario"][col] = datos["inventario"][col].map(_decimal)
    return datos


# ── Darle la forma de las tablas de marts ─────────────────────────────────────

def _tienda(serie: pd.Series) -> pd.Series:
    """Trim/Clean/Upper, igual que el Power Query y que el cargador de Drive."""
    s = (serie.fillna("").astype(str).str.replace(r"[\x00-\x1f]", "", regex=True)
         .str.replace(r"\s+", " ", regex=True).str.strip().str.upper())
    return s.where(s != "", None)


def _producto(codigo: pd.Series) -> pd.Series:
    """`PCN01` -> `[PCN01]`: la MV saca el código de lo que hay entre corchetes."""
    c = codigo.fillna("").astype(str).str.strip().str.upper()
    return ("[" + c + "]").where(c != "", None)


def _origen(df: pd.DataFrame, salida: pd.DataFrame) -> pd.DataFrame:
    salida["CARGA_ID"] = df["carga_id"].astype(str)
    salida["ARCHIVO_ORIGEN"] = df["archivo"].fillna("").astype(str).str.slice(0, 500)
    salida["SUBIDO_EN"] = df["cargado_en"].astype(str)
    return salida


def _vacio(valor: pd.Series) -> pd.Series:
    s = valor.fillna("").astype(str).str.strip()
    return s.where(s != "", None)


def construir_ventas(df: pd.DataFrame) -> pd.DataFrame:
    tienda = _tienda(df["nombre_tienda"])
    salida = pd.DataFrame({
        "CLIENTE": df["cliente"],
        "FECHA": pd.to_datetime(df["fecha"]).dt.strftime("%Y-%m-%d"),
        "PRODUCTO": _producto(df["codigo"]),
        "NOMBRE_TIENDA": tienda,
        # Texto y sin ceros de más: la tabla es VARCHAR y la MV hace `unidades::NUMERIC`.
        "UNIDADES": df["unidades"].map(lambda u: format(u.normalize(), "f")
                                       if hasattr(u, "normalize") else str(u)),
        "CANAL VENTA": _vacio(df["canal_venta"]),
        "CIUDAD": _vacio(df["ciudad"]),
        "ID_TIENDA": (df["cliente"] + tienda).where(tienda.notna(), None),
    })
    salida = salida.reindex(columns=COLS_VENTAS)
    return _origen(df, salida)


def _numero(serie: pd.Series) -> pd.Series:
    return serie.map(lambda u: None if u is None or pd.isna(u)
                     else format(u.normalize(), "f") if hasattr(u, "normalize") else str(u))


def construir_inventario(df: pd.DataFrame) -> pd.DataFrame:
    tienda = _tienda(df["nombre_tienda"])
    salida = pd.DataFrame({
        "CLIENTE": df["cliente"],
        "PRODUCTO": _producto(df["codigo"]),
        "NOMBRE_TIENDA": tienda,
        "COD_CLIENTE": _vacio(df["cod_cliente"]),
        "INVENTARIO": _numero(df["inventario"]),
        # ⚠ El cargador de Drive rellenaba con 0 el máximo que el retailer no manda, y
        # la MV ya sabe que un '0' no es un máximo. Se conserva tal cual.
        "MAXIMO": _numero(df["maximo"]).fillna("0"),
        # Sin tienda (Leopharma, Life) el id queda vacío y la MV lo pasa a `(sin tienda)`.
        "ID_TIENDA": (df["cliente"] + tienda).where(tienda.notna(), None),
    })
    return _origen(df, salida.reindex(columns=COLS_INV))


def construir_tiendas(ventas: pd.DataFrame, inventario: pd.DataFrame) -> pd.DataFrame:
    """El catálogo de tiendas: las que aparecen en el sell-out o en el inventario vigentes."""
    t = pd.concat([ventas[["CLIENTE", "NOMBRE_TIENDA", "ID_TIENDA"]],
                   inventario[["CLIENTE", "NOMBRE_TIENDA", "ID_TIENDA"]]], ignore_index=True)
    t = t.dropna(subset=["NOMBRE_TIENDA"])
    # ⚠ Por (cliente, tienda), no solo por tienda como hacía el cargador de Drive: dos
    # retailers con una tienda «CENTRO» son dos tiendas.
    return t.drop_duplicates(subset=["CLIENTE", "NOMBRE_TIENDA"]).reset_index(drop=True)


# ── Comparar con lo que hay en marts ──────────────────────────────────────────

def _huella(df: pd.DataFrame, cantidad: str) -> dict:
    """`{carga_id: (filas, unidades)}`: lo que identifica un estado de la tabla."""
    if df.empty:
        return {}
    g = df.assign(_n=pd.to_numeric(df[cantidad], errors="coerce").fillna(0)).groupby("CARGA_ID")
    return {str(k): (int(v["_n"].size), round(float(v["_n"].sum()), 2)) for k, v in g}


def _huella_marts(lo: DBLoader, tabla: str, cantidad: str) -> dict | None:
    """La misma huella, leída de marts. `None` si la tabla aún no tiene `carga_id`."""
    try:
        with lo.get_connection() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT carga_id, count(*), "
                        f"COALESCE(sum(NULLIF(btrim({cantidad}), '')::numeric), 0) "
                        f"FROM marts.{tabla} GROUP BY 1")
            return {str(c): (int(n), round(float(s), 2)) for c, n, s in cur.fetchall()}
    except psycopg2.Error:
        return None        # primera corrida: la columna `carga_id` todavía no existe


def _unidades_por_cliente_marts(lo: DBLoader) -> dict:
    with lo.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT cliente, COALESCE(sum(NULLIF(btrim(unidades), '')::numeric), 0) "
                    "FROM marts.bi_cuentas_clave_ventas GROUP BY 1")
        return {c: float(s) for c, s in cur.fetchall()}


def comparar(ventas: pd.DataFrame, lo: DBLoader) -> list[dict]:
    """Por retailer: unidades en `marts` hoy y unidades que llegarían de la intranet."""
    actual = _unidades_por_cliente_marts(lo)
    nuevo = (ventas.assign(_n=pd.to_numeric(ventas["UNIDADES"], errors="coerce").fillna(0))
             .groupby("CLIENTE")["_n"].sum().to_dict()) if not ventas.empty else {}
    filas = []
    for cliente in sorted(set(actual) | set(nuevo)):
        a, n = actual.get(cliente, 0.0), float(nuevo.get(cliente, 0.0))
        caida = (a - n) / a if a > 0 else 0.0
        filas.append({"cliente": cliente, "marts": a, "intranet": n, "caida": caida,
                      "bloquea": a > 0 and caida > CAIDA_MAXIMA})
    return filas


def _imprimir(filas: list[dict]) -> None:
    print(f"{'CLIENTE':<36}{'marts':>14}{'intranet':>14}{'cambio':>9}")
    for f in filas:
        cambio = f"{-f['caida'] * 100:+.1f}%" if f["marts"] else "nuevo"
        marca = "  <-- BLOQUEA" if f["bloquea"] else ""
        print(f"{f['cliente'][:35]:<36}{f['marts']:>14,.0f}{f['intranet']:>14,.0f}"
              f"{cambio:>9}{marca}")


# ── Cargar ────────────────────────────────────────────────────────────────────

def _upsert_clientes(lo: DBLoader, retailers: pd.DataFrame) -> int:
    """
    `bi_cclave_cliente` (retailer -> tercero de Odoo) ahora se administra en la intranet.

    Upsert y no reemplazo: la tabla es una semilla con su `nota`, y la MV la usa en un
    JOIN — vaciarla un instante dejaría todo el sell-out sin tercero.
    """
    pares = [(r.cliente, int(r.tercero_id)) for r in retailers.itertuples()
             if pd.notna(r.tercero_id)]
    if not pares:
        return 0
    cambiadas = 0
    with lo.get_connection() as conn, conn.cursor() as cur:
        # Una a una y no en lote: son una docena, y `rowcount` tras un `execute_batch`
        # solo cuenta el último lote.
        for par in pares:
            cur.execute("""
                INSERT INTO marts.bi_cclave_cliente (cliente, tercero_id, nota)
                VALUES (%s, %s, 'desde la intranet')
                ON CONFLICT (cliente) DO UPDATE SET tercero_id = EXCLUDED.tercero_id
                WHERE marts.bi_cclave_cliente.tercero_id IS DISTINCT FROM EXCLUDED.tercero_id
            """, par)
            cambiadas += cur.rowcount
        conn.commit()
    return cambiadas


def cargar(forzar: bool = False, refrescar_mv: bool = True) -> bool:
    """
    Copia a `marts` lo vigente de la intranet. Devuelve `False` si abortó.

    `refrescar_mv=False` cuando lo llama `run_dw.py`, que refresca todas las MV después.
    """
    try:
        datos = leer_intranet()
    except LecturaIncompleta as exc:
        logging.error(f"cuentas clave: {exc}. No se toca marts.")
        return False
    if datos is None:
        logging.info(f"cuentas clave: faltan {ENV_API} y/o {ENV_TOKEN}; el puente con la "
                     "intranet no está encendido y no se toca nada.")
        return True

    ventas = construir_ventas(datos["ventas"])
    inventario = construir_inventario(datos["inventario"])
    logging.info(f"cuentas clave (intranet): {len(ventas):,} filas de sell-out, "
                 f"{len(inventario):,} de inventario, {len(datos['retailers'])} retailers")

    if ventas.empty:
        logging.error("cuentas clave: la intranet devolvió CERO filas de sell-out. No se "
                      "toca marts. ¿Se corrió `sembrar_cclave --aplicar` en la intranet?")
        return False

    lo = DBLoader()
    bloquean = [f for f in comparar(ventas, lo) if f["bloquea"]]
    if bloquean and not forzar:
        for f in bloquean:
            logging.error(f"cuentas clave: {f['cliente']} pasaría de {f['marts']:,.0f} a "
                          f"{f['intranet']:,.0f} unidades ({-f['caida'] * 100:+.0f}%).")
        logging.error("cuentas clave: carga ABORTADA, marts conserva lo anterior. Si la "
                      "caída es correcta, corre `cargar --forzar`.")
        return False

    ok = True
    cambiadas = []
    if _huella(ventas, "UNIDADES") != _huella_marts(lo, "bi_cuentas_clave_ventas", "unidades"):
        if lo.cargar(ventas, "bi_cuentas_clave_ventas", schema="marts", if_exists="replace",
                     source_file="intranet (cargas de cuentas clave)"):
            cambiadas.append("bi_cuentas_clave_ventas")
        else:
            logging.error(f"bi_cuentas_clave_ventas: {lo.ultimo_error}")
            ok = False
    else:
        logging.info("bi_cuentas_clave_ventas: sin cambios, no se recarga")

    if _huella(inventario, "INVENTARIO") != _huella_marts(
            lo, "bi_inventario_cclave", "inventario"):
        if lo.cargar(inventario, "bi_inventario_cclave", schema="marts",
                     if_exists="replace", source_file="intranet (cargas de cuentas clave)"):
            cambiadas.append("bi_inventario_cclave")
        else:
            logging.error(f"bi_inventario_cclave: {lo.ultimo_error}")
            ok = False
    else:
        logging.info("bi_inventario_cclave: sin cambios, no se recarga")

    if cambiadas:
        tiendas = construir_tiendas(ventas, inventario)
        if lo.cargar(tiendas, "bi_tiendas_cclave", schema="marts", if_exists="replace",
                     source_file="intranet (cargas de cuentas clave)"):
            cambiadas.append("bi_tiendas_cclave")
        else:
            logging.error(f"bi_tiendas_cclave: {lo.ultimo_error}")
            ok = False

    n = _upsert_clientes(lo, datos["retailers"])
    if n:
        logging.info(f"bi_cclave_cliente: {n} retailer(s) nuevos o con otro tercero")
        cambiadas = cambiadas or ["bi_cuentas_clave_ventas"]    # el JOIN de la MV cambió

    if cambiadas and refrescar_mv:
        try:
            from refrescar_mv_dashboards import refrescar_dependientes
            refrescar_dependientes(cambiadas)
        except Exception as e:                                    # noqa: BLE001
            logging.error(f"refresco de las MV de cuentas clave: {e}")
    return ok


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "cargar":
        sys.exit(0 if cargar(forzar="--forzar" in sys.argv) else 1)
    if cmd == "comparar":
        try:
            datos = leer_intranet()
        except LecturaIncompleta as exc:
            sys.exit(f"No se pudo leer la intranet: {exc}")
        if datos is None:
            sys.exit(f"Faltan {ENV_API} y/o {ENV_TOKEN}.")
        _imprimir(comparar(construir_ventas(datos["ventas"]), DBLoader()))
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
